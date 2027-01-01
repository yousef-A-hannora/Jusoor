"""The web search is used only while it gives real answers (2026-12-29: Yahoo answered "plastic factory Egypt" with
Microsoft help pages, and the collector stored what it found). No internet: a small server plays SearXNG."""

import asyncio
import json
import os
import subprocess
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from shared import search_health
from shared.config import COLLECTOR_DIR, use_collector

use_collector()
from harness.collector import discovery  # noqa: E402


class FakeSearxng:
    """good: every known company is found. bad: only `found` of them, the rest get pages about something else."""

    def __init__(self):
        self.found, self.queries, self.engines_down = 99, [], False
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)["q"][0]
                fake.queries.append(query)
                known = [q for q, _ in search_health.KNOWN]
                results = [{"url": "https://www.fbi.gov/phishing", "title": "Phishing", "content": ""}]
                if query in known and known.index(query) < fake.found:
                    results.append({"url": "https://www." + dict(search_health.KNOWN)[query] + "/en", "title": query})
                body = json.dumps({"results": [] if fake.engines_down else results,
                                   "unresponsive_engines": [["brave", "too many requests"]]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:" + str(self.server.server_port)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def searxng(monkeypatch):
    fake = FakeSearxng()
    monkeypatch.setattr(search_health, "PAUSE", 0)
    monkeypatch.setattr(discovery, "SEARXNG_URL", fake.url)
    monkeypatch.setenv("JUSOOR_SEARXNG_URL", fake.url)
    search_health.forget()
    yield fake
    fake.server.shutdown()
    fake.server.server_close()
    search_health.forget()


def test_search_that_finds_known_companies_is_used(searxng):
    assert search_health.problem(searxng.url) is None


def test_search_as_broken_as_on_the_server_is_not_used(searxng):
    searxng.found = 3                                   # 2026-12-31 on the server: 3 of 10
    assert "unrelated" in search_health.problem(searxng.url)


def test_engines_that_refuse_us_are_not_used(searxng):
    searxng.engines_down = True
    assert search_health.problem(searxng.url)


def test_the_answer_is_kept_so_the_check_itself_does_not_hammer(searxng):
    searxng.found = 0
    search_health.problem(searxng.url)
    asked = len(searxng.queries)
    assert asked <= len(search_health.KNOWN)
    search_health.problem(searxng.url)
    assert len(searxng.queries) == asked


def test_search_is_used_again_after_it_recovers(searxng, monkeypatch):
    searxng.found = 0
    assert search_health.problem(searxng.url)
    searxng.found = 99
    now = search_health.time.monotonic()
    monkeypatch.setattr(search_health.time, "monotonic", lambda: now + search_health.BAD_FOR + 1)
    assert search_health.problem(searxng.url) is None


def test_no_server_is_reported_as_not_reachable():
    search_health.forget()
    assert search_health.problem("http://127.0.0.1:9") == search_health.NOT_REACHABLE
    search_health.forget()


def test_a_host_that_only_contains_the_name_is_not_a_hit():
    assert not search_health.is_site("https://notalmarai.com/", "almarai.com")
    assert not search_health.is_site("https://fbi.gov/almarai.com", "almarai.com")
    assert search_health.is_site("https://shop.almarai.com/x", "almarai.com")


def test_the_collector_reaches_our_own_searxng_on_an_internal_address(searxng):
    """shared.url_safety refuses internal addresses and ports other than 80 and 443; SearXNG is http://searxng:8080."""
    urls, error = discovery.searxng_search(search_health.KNOWN[0][0])
    assert error is None and any(search_health.KNOWN[0][1] in url for url in urls)


def test_the_collector_starts_with_only_its_own_folder_on_the_path():
    """As in deploy/docker-compose.yml: PYTHONPATH is agents/collector, and `shared` is two folders up."""
    done = subprocess.run([sys.executable, "-c", "import harness.collector.discovery"], cwd=COLLECTOR_DIR,
                          env={**os.environ, "PYTHONPATH": str(COLLECTOR_DIR)}, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


def run_discovery(monkeypatch, search_pass=None):
    monkeypatch.setattr(discovery, "seed_rule_sources", lambda conn: 0)
    monkeypatch.setattr(discovery, "latest_cc_index", lambda: None)
    passes = []
    monkeypatch.setattr(discovery, "search_pass", search_pass or (lambda *a, **k: passes.append(1) or {}))
    return discovery.run(None, log=lambda m: None), passes


def test_discovery_does_not_search_with_a_broken_engine(searxng, monkeypatch):
    searxng.found = 3
    summary, passes = run_discovery(monkeypatch)
    assert not passes and "unrelated" in summary["searxng"]


def test_discovery_searches_with_a_good_engine(searxng, monkeypatch):
    summary, passes = run_discovery(monkeypatch)
    assert passes and summary["searxng"] == "ok"


def test_an_engine_that_breaks_during_a_pass_is_not_used_by_the_next(searxng, monkeypatch):
    stopped = {"searxng": discovery.UNRELATED_STOPPED}
    run_discovery(monkeypatch, lambda *a, **k: stopped)
    assert not discovery.searxng_up()


def test_signal_collector_skips_the_search_and_keeps_the_check(searxng):
    """ok stays True: with False the company would be read again every few minutes while the search is broken."""
    from agents.signal_collector.connectors.company_site import search_searxng_fallback
    from agents.signal_collector.matcher import CompanyTarget

    searxng.found = 0
    company = CompanyTarget(company_id=1, company_key="d:x.com|EG", company_name="Nile Plastics", country="EG",
                            city=None, domain="x.com", website="https://x.com")
    found, ok = asyncio.run(search_searxng_fallback(company))
    assert found == [] and ok is True
    assert not any("Nile Plastics" in q for q in searxng.queries)


def test_scorer_live_search_refuses_a_broken_engine(searxng):
    from agents.scorer import live_search

    searxng.found = 0
    with pytest.raises(RuntimeError, match="unrelated"):
        live_search._default_searxng_fetch(searxng.url, "Nile Plastics tender")


def test_enricher_search_is_unavailable_with_a_broken_engine(searxng):
    from agents.enricher.engine import SharedSearch

    searxng.found = 0
    turns = []
    answer = SharedSearch(lambda: turns.append(1), base_url=searxng.url).search("Nile Plastics Egypt")
    assert answer.unavailable and "unrelated" in answer.error and not turns


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
