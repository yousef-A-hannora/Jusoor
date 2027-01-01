"""Offline concurrency tests for the PostgreSQL worker and shared tools."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event, Lock
from types import SimpleNamespace
from unittest.mock import Mock

from agents.enricher.integrations.fetcher import PoliteFetcher
from agents.enricher.integrations.llm import ProviderSession
from agents.enricher.integrations.search import SearxngSearchTool, SqliteQueryCache
from agents.enricher.runtime.worker import EnrichmentWorker
from shared.schemas.enrichment_schemas import EnrichmentResult


def test_worker_refills_free_slots_and_isolates_failed_job():
    jobs = [SimpleNamespace(company_id=i) for i in range(5)]
    queue, pipeline = Mock(), Mock()
    pipeline.extractor.session.resume_at = 0
    barrier = Barrier(2, timeout=4)
    refilled = Event()
    guard = Lock()
    active = peak = 0

    def claim(limit):
        assert 0 < limit <= 2
        batch = jobs[:limit]
        del jobs[:limit]
        return batch

    def enrich(job):
        nonlocal active, peak
        with guard:
            active += 1
            peak = max(peak, active)
        try:
            if job.company_id < 2:
                barrier.wait()
            if job.company_id == 0:
                assert refilled.wait(4)
            if job.company_id == 1:
                raise ValueError("fixture")
            if job.company_id == 2:
                refilled.set()
            return EnrichmentResult(company_id=job.company_id)
        finally:
            with guard:
                active -= 1

    queue.claim.side_effect = claim
    pipeline.enrich.side_effect = enrich
    worker = EnrichmentWorker(queue, pipeline, concurrency=2)
    assert worker.run_once(limit=4) == 3
    assert peak == 2
    assert {c.args[0] for c in queue.complete.call_args_list} == {0, 2, 3}
    queue.fail.assert_called_once_with(1, "ValueError: fixture", max_attempts=3)
    assert [j.company_id for j in jobs] == [4]


def test_provider_usage_is_thread_local_and_calls_are_serialized():
    session = ProviderSession("test", None, "model")
    session.client = Mock()
    ready = Barrier(2, timeout=4)
    guard = Lock()

    def create(**kwargs):
        assert guard.acquire(blocking=False)
        try:
            tokens = int(kwargs["messages"][0]["content"])
            return SimpleNamespace(usage=SimpleNamespace(prompt_tokens=tokens, completion_tokens=2),
                                   choices=[SimpleNamespace(message=SimpleNamespace(content="{}"))])
        finally:
            guard.release()

    session.client.chat.completions.create.side_effect = create

    def run(tokens):
        session.usage.clear()
        ready.wait()
        session.request("extract", str(tokens))
        ready.wait()
        return dict(session.usage)

    with ThreadPoolExecutor(max_workers=2) as pool:
        reports = list(pool.map(run, [10, 20]))
    assert [r["prompt_tokens"] for r in reports] == [10, 20]
    assert all(r["extract_calls"] == 1 for r in reports)
    assert not session.usage


def test_search_cache_shared_across_threads(tmp_path):
    cache = SqliteQueryCache(tmp_path / "queries.sqlite")
    tool = SearxngSearchTool(cache=cache, pause_seconds=0)
    tool.http.get = Mock()
    tool.http.get.return_value.json.return_value = {"results": [{"url": "https://example.org"}]}
    start = Barrier(2, timeout=4)

    def search(_):
        start.wait()
        return tool.search("example")

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(search, range(2)))
    assert sorted(r.cached for r in results) == [False, True]
    tool.http.get.assert_called_once()
    cache._conn.close()


def test_fetches_on_different_sites_overlap_with_separate_sessions(monkeypatch):
    fetcher = PoliteFetcher(site_delay_seconds=0)
    ready = Barrier(2, timeout=4)

    def fetch(domain, *args):
        ready.wait()
        return fetcher.http

    monkeypatch.setattr(fetcher, "_fetch", fetch)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(fetcher.fetch, ["https://one.eg", "https://two.eg"])
    assert first is not second
    first.close()
    second.close()


def test_shutdown_drains_claimed_jobs_and_stops_refilling():
    queue, pipeline = Mock(), Mock()
    pipeline.extractor.session.resume_at = 0
    queue.claim.return_value = [SimpleNamespace(company_id=i) for i in range(2)]
    worker = EnrichmentWorker(queue, pipeline, concurrency=2)

    def enrich(job):
        worker.request_stop()
        return EnrichmentResult(company_id=job.company_id)

    pipeline.enrich.side_effect = enrich
    assert worker.run_once(limit=5) == 2
    queue.claim.assert_called_once_with(limit=2)
    assert queue.complete.call_count == 2
