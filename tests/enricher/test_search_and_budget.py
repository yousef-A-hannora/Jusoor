"""Offline checks for search, provider budgets and source attribution."""

from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from openai import RateLimitError

from agents.enricher.integrations.fetcher import FetchedPage
from agents.enricher.integrations.llm import ProviderSession
from agents.enricher.integrations.search import SearchHit, SearchResponse
from agents.enricher.integrations.social import FacebookLookupTool
from agents.enricher.rules.normalize import normalize_description
from agents.enricher.workflow.adaptive import AdaptivePipeline
from agents.enricher.workflow.context import CompanyContext
from agents.enricher.workflow.extractor import LLMFieldExtractor
from shared.schemas.enrichment_schemas import EnrichmentJob


def make_pipeline(hits, limit=4):
    search, fetcher = Mock(), Mock()
    search.search.side_effect = lambda q: SearchResponse(query=q, hits=hits)
    fetcher.fetch.side_effect = AssertionError("Unexpected fetch")
    return AdaptivePipeline(
        search_tool=search, fetcher=fetcher,
        social_tool=FacebookLookupTool(search, fetcher, enabled=True),
        extractor=LLMFieldExtractor(api_key="", base_url=None, model="test"),
        max_queries_per_lead=limit,
    )


@pytest.mark.parametrize("limit", [1, 3, 5])
def test_long_listing_search_uses_identifiers_before_stopping(limit):
    record = EnrichmentJob(
        company_id=7, company_name="Landscaping Company Irrigation networks Annual maintenance contracts",
        country="EG", city="الجيزة", missing_fields=["email"], dry_run=True,
        known={"phone": "+201001234567", "domain": "garden.test", "industry": "agriculture",
               "description": "Garden maintenance in Giza"},
    )
    pipeline = make_pipeline([], limit)
    pipeline.max_pages_per_site = 0
    expected = ["Landscaping Irrigation networks Giza", "شركة لاند سكيب شبكات ري الجيزة",
                "01001234567", "1001234567 landscaping", "garden.test"]
    assert pipeline.enrich(record).queries_used == expected[:limit]


def test_cross_language_hit_requires_matching_phone_and_city():
    record = EnrichmentJob(
        company_id=8, company_name="Landscaping Company Irrigation networks Annual maintenance contracts",
        country="EG", city="الجيزة", missing_fields=["email"], dry_run=True,
        known={"phone": "+201001234567"},
    )
    pipeline = make_pipeline([
        SearchHit("https://listing.eg/a", "حدائق الجيزة", "01001234567"),
        SearchHit("https://listing.eg/b", "حدائق القاهرة", "01001234567"),
        SearchHit("https://listing.eg/c", "حدائق الجيزة", "01001234568"),
    ], limit=1)
    result = pipeline.enrich(record)
    assert [item["source_url"] for item in result.evidence_store] == ["https://listing.eg/a"]
    assert not result.verification["promotion_allowed"]


def test_unique_domain_cap_still_allows_contact_pages_and_counts_subdomains():
    c = CompanyContext(job(), max_unique_domains=1, max_pages_per_site=2)
    c.record_visit("https://nilepack.eg")
    assert not c.can_visit("https://other.eg", 6)
    assert c.can_visit("https://help.nilepack.eg/contact", 6)
    c.record_visit("https://help.nilepack.eg/contact")
    assert not c.can_visit("https://nilepack.eg/branches", 6)


@pytest.mark.parametrize("total,unique,expected", [(6, 3, 3), (2, 3, 2), (6, 1, 1), (0, 3, 0)])
def test_failed_site_recovery_charges_each_attempt(total, unique, expected):
    record = job()
    record.known.update(phone="+201001234567", website="https://oldsite.eg", domain="oldsite.eg")
    record.missing_fields = ["email"]
    pipeline = make_pipeline([
        SearchHit(f"https://{host}.eg", "Nile Pack", "Nile Pack Cairo")
        for host in ("alternate", "another", "third")
    ], limit=1)
    pipeline.max_page_attempts = total
    pipeline.max_unique_domains = unique
    pipeline.exploratory_limit = 2
    pipeline.fetcher.fetch.side_effect = lambda url, **kw: FetchedPage(url, url, 503, error="offline")
    result = pipeline.enrich(record)
    assert pipeline.fetcher.fetch.call_count == expected
    assert len(result.queries_used) == 1
    assert sum(step["cost"]["page_attempts"] for step in result.action_trace) == expected
    last = result.action_trace[-1]
    assert last["visited_domains"] == expected
    assert last["remaining_budget"]["unique_domains"] == unique - expected
    assert last["remaining_budget"]["page_attempts"] == total - expected
    assert last["remaining_budget"]["exploratory_visits"] == 2 - max(0, expected - 1)
    assert last["stop_reason"] == result.stop_reason


@pytest.mark.parametrize("city,host,expected", [
    ("عنيزة", "second.com", 0.70),
    ("Riyadh", "second.com", 0.0),
    ("عنيزة", "maps.first.com", 0.0),
])
def test_listing_confidence_does_not_grant_ownership(city, host, expected):
    record = EnrichmentJob(
        company_id=9, company_name="مخبز الوفاء", country="SA", city="Unayzah", tier="silver",
        known={"phone": "+966501234567", "industry": "Bakery", "description": "Bakery in Unayzah"},
        missing_fields=["website"], dry_run=True,
    )
    pipeline = make_pipeline([
        SearchHit("https://first.com/a", "مخبز الوفاء", "Opening hours"),
        SearchHit("https://first.com/a", "مخبز الوفاء للخبز", "Unaizah +966 50 123 4567"),
        SearchHit(f"https://{host}/b", "مخبز الوفاء", f"{city} +966 50 123 4567"),
    ], limit=1)
    result = pipeline.enrich(record)
    assert result.identity_confidence == expected
    if expected:
        assert result.verification["identity_status"] == "probable"
        assert len(result.identity_evidence) == 2
    assert not result.verification["website_verified"]
    assert not result.verification["verified_contact_ids"]
    assert not result.verification["promotion_allowed"]


def test_disabled_domain_guessing_skips_search_templates_and_probes(monkeypatch):
    from agents.enricher.config import EnricherSettings
    from agents.enricher.workflow.discovery import search_templates

    assert EnricherSettings.model_fields["enricher_max_domains"].default == 0
    guess = Mock(side_effect=AssertionError("unexpected domain generation"))
    monkeypatch.setattr("agents.enricher.workflow.discovery.domains", guess)
    monkeypatch.setattr("agents.enricher.workflow.planner.domains", guess)
    assert all(reason != "domain guess" for _, reason in search_templates(CompanyContext(job())))
    result = make_pipeline([], limit=12).enrich(job())
    assert result.queries_used
    guess.assert_not_called()


def job():
    return EnrichmentJob(
        company_id=1, company_name="Nile Pack", country="EG", city="Cairo",
        known={"industry": "packaging", "description": "Makes boxes in Cairo"},
        missing_fields=["phone", "email", "website"], dry_run=True,
    )


@pytest.mark.parametrize("name,city", [("Nile Pack", "New Cairo"), ("نيل باك", "القاهرة الجديدة")])
def test_templated_discovery_rejects_unrelated_business(name, city):
    record = job()
    record.company_name, record.city = name, city
    pipeline = make_pipeline([
        SearchHit("https://other.example/", "Delta Motors", f"{city} +201001234567 sales@other.example"),
    ], limit=10)
    result = pipeline.enrich(record)
    assert result.queries_used[0] == f'"{name}" {city}'
    assert f"{name} {city} facebook" in result.queries_used
    assert not result.filled
    pipeline.fetcher.fetch.assert_not_called()


@pytest.mark.parametrize("limit", [0, 1, 2, 3, 4])
def test_search_budget_includes_social(limit):
    pipeline = make_pipeline([], limit)
    result = pipeline.enrich(job())
    assert len(result.queries_used) == pipeline.search_tool.search.call_count == limit


@pytest.mark.parametrize("limit,expected_calls", [(3, 3), (12, 4)])
def test_expand_until_phone_is_corroborated(limit, expected_calls):
    pipeline = make_pipeline([], limit)
    pipeline.social_tool.enabled = False
    record = job()
    record.missing_fields = ["phone"]

    def search(query):
        hits = [SearchHit("https://mapcarta.com/nile", "Nile Pack", "Cairo packaging")]
        if "WhatsApp" in query:
            hits.append(SearchHit("https://yalqa.com/nile", "Nile Pack", "Tel: +201001234567"))
        if "+201001234567" in query:
            hits.append(SearchHit("https://foursquare.com/nile", "Nile Pack", "Tel: +201001234567"))
        return SearchResponse(query=query, hits=hits)

    pipeline.search_tool.search.side_effect = search
    result = pipeline.enrich(record)
    assert len(set(result.queries_used)) == len(result.queries_used) == expected_calls
    assert ("phone" in result.filled) == (limit >= 4)


def test_repeated_evidence_exhausts_templates_without_repeating_queries():
    pipeline = make_pipeline([SearchHit("https://mapcarta.com/nile", "Nile Pack", "Cairo packaging")], 12)
    pipeline.social_tool.enabled = False
    record = job()
    record.missing_fields = ["phone"]
    result = pipeline.enrich(record)
    assert '"Nile Pack" Cairo contact' in result.queries_used
    assert "Nile Pack site:linkedin.com" in result.queries_used
    assert 5 <= len(result.queries_used) <= 8
    assert len(set(result.queries_used)) == len(result.queries_used)
    assert "phone" not in result.filled


def test_discovered_alias_refreshes_phone_search(monkeypatch):
    monkeypatch.setattr(
        "agents.enricher.workflow.adaptive.extract_bilingual_alias",
        lambda name, snippets: "نيل باك" if snippets else None,
    )
    pipeline = make_pipeline(
        [SearchHit("https://mapcarta.com/nile", "Nile Pack", "Cairo packaging")], 2
    )
    record = job()
    record.missing_fields = ["phone"]
    result = pipeline.enrich(record)
    assert result.queries_used[0] == '"Nile Pack" Cairo'
    assert result.queries_used[1].startswith('"نيل باك" Cairo (phone')


def test_complete_record_needs_no_expansion():
    pipeline = make_pipeline([
        SearchHit("https://mapcarta.com/nile", "Nile Pack", "Tel: +201001234567"),
        SearchHit("https://yalqa.com/nile", "Nile Pack", "Tel: +201001234567"),
    ], 12)
    record = job()
    record.missing_fields = ["phone"]
    result = pipeline.enrich(record)
    assert not result.still_missing
    assert len(result.queries_used) == 1


@pytest.mark.parametrize("other_host,expected", [("local.foursquare.com", False), ("yalqa.com", True)])
def test_targeted_contact_search_requires_distinct_sources(other_host, expected):
    pipeline = make_pipeline([], limit=3)
    pipeline.social_tool.enabled = False

    def search(query):
        hits = [SearchHit("https://mapcarta.com/nile", "Nile Pack", "Cairo packaging")]
        if "WhatsApp" in query:
            assert "واتساب" in query
            hits = [
                SearchHit(url=f"https://{host}/nile", title="Nile Pack", snippet="Tel: +201001234567")
                for host in ("foursquare.com", other_host)
            ]
        return SearchResponse(query=query, hits=hits)

    pipeline.search_tool.search.side_effect = search
    record = job()
    record.missing_fields = ["phone"]
    result = pipeline.enrich(record)
    assert len(result.queries_used) == 3
    assert ("phone" in result.filled) == expected
    assert "website" not in result.filled


@pytest.mark.parametrize("number", ["971-050-1234567", "00971 050 1234567", "+971 (0)50 1234567"])
def test_registry_contact_beyond_prompt_limit(number):
    hits = [SearchHit(f"https://wanderlog.com/{i}", "Nile Pack", "Tel: +971501111111") for i in range(6)]
    hits.append(SearchHit("https://services.dha.gov.ae/directory/nile", "Nile Pack", number))
    record = job()
    hits.append(SearchHit("https://yalqa.com/nile", "Nile Pack", "Tel: +971501234567"))
    record.country = "AE"
    record.city = "Dubai"
    result = make_pipeline(hits).enrich(record)
    assert result.filled["phone"].value == "+971501234567"
    assert result.filled["phone"].source_url == hits[-2].url


def test_map_contact_from_social_search():
    pipeline = make_pipeline([])
    def search(query):
        hits = [SearchHit("https://yalqa.com/nile", "Nile Pack", "Cairo +201001234567")]
        if "facebook" in query:
            hits.append(SearchHit("https://mapcarta.com/nile", "Nile Pack", "Cairo +201001234567"))
        return SearchResponse(query=query, hits=hits)

    pipeline.search_tool.search.side_effect = search
    result = pipeline.enrich(job())
    assert result.filled["phone"].value == "+201001234567"
    assert "website" not in result.filled
    assert len(result.queries_used) == 4


def test_contact_vote_tie_and_repeated_host():
    hits = [
        SearchHit("https://mapcarta.com/a", "Nile Pack", "Tel: +201001234567"),
        SearchHit("https://ar.mapcarta.com/b", "Nile Pack", "Tel: +201001234567"),
        SearchHit("https://yalqa.com/nile", "Nile Pack", "Tel: +201001234568"),
    ]
    result = make_pipeline(hits).enrich(job())
    assert "phone" not in result.filled
    assert "phone" in result.still_missing
    assert not result.conflicts  # Neither number has two independent sources.


@pytest.mark.parametrize("foreign", [True, False])
def test_contact_search_checks_site_country_before_acceptance(foreign):
    pipeline = make_pipeline([], limit=8)
    pipeline.social_tool.enabled = False
    url = "https://nilepack.eg"

    def search(query):
        hits = [SearchHit(url, "Nile Pack", "Cairo packaging")] if "WhatsApp" in query else []
        return SearchResponse(query=query, hits=hits)

    pipeline.search_tool.search.side_effect = search
    pipeline.fetcher.fetch.side_effect = None
    pipeline.fetcher.fetch.return_value = FetchedPage(
        url=url, final_url=url, status=200,
        text="Nile Pack headquarters +971501234567, Cairo branch +201001234567",
        structured={"phone": "+971501234567" if foreign else "+201001234567"},
    )
    result = pipeline.enrich(job())
    if foreign:
        assert f"site_rejected: {url}" in result.notes
        assert not result.filled
    else:
        assert result.filled["phone"].value == "+201001234567"
        assert result.filled["website"].value == url
    pipeline.fetcher.fetch.assert_called_once()


def test_directory_publisher_cannot_claim_structured_company():
    url = "https://localguide.eg/co/nilepack"
    pipeline = make_pipeline([SearchHit(url, "Nile Pack", "Nile Pack in Cairo")])
    pipeline.fetcher.fetch.side_effect = None
    pipeline.fetcher.fetch.return_value = FetchedPage(
        url=url, final_url=url, status=200, text="Nile Pack in Cairo",
        structured={"company_name": "Nile Pack"}, meta={"og:site_name": "Local Guide"},
    )
    result = pipeline.enrich(job())
    assert "website" not in result.filled
    pipeline.fetcher.fetch.assert_not_called()  # No ownership hint for this publisher.
    assert normalize_description("Nile Pack is a business listed in Cairo.") is None


@pytest.mark.parametrize("city,address,location,accepted", [
    ("القاهرة", "", "Cairo", True),
    ("abu-dhabi", "", "Abu Dhabi", True),
    ("الغردقة", "El Gouna, Marina Road", "El Gouna", False),
    ("الغردقة", "El Gouna, Marina Road", "Paris", False),
])
def test_brand_location_corroboration(city, address, location, accepted):
    url = "https://nilepack.com"
    pipeline = make_pipeline([SearchHit(url, "Nile Pack", "Packaging")], limit=2)
    pipeline.fetcher.fetch.side_effect = None
    pipeline.fetcher.fetch.return_value = FetchedPage(
        url=url, final_url=url, status=200, text=f"Nile Pack in {location}",
    )
    record = job()
    record.city = city
    record.known = {"address": address}
    record.missing_fields = ["website"]
    result = pipeline.enrich(record)
    assert ("website" in result.filled) == accepted


def test_corroborated_snippets_resolve_contact_before_social():
    url = "https://wanderlog.com/place/123456789"
    pipeline = make_pipeline([
        SearchHit(url=url, title="Nile Pack", snippet="Tel: +201001234567"),
        SearchHit(url="https://yalqa.com/nile", title="Nile Pack", snippet="Tel: +201001234567"),
    ])
    pipeline.social_tool.lookup = Mock(side_effect=AssertionError("Unexpected Facebook lookup"))
    pipeline.extractor.session.api_key = "test"
    pipeline.extractor.session.request = Mock(side_effect=AssertionError("No email evidence"))
    result = pipeline.enrich(job())
    assert result.new_level == "gold"
    assert result.filled["phone"].source_url == url
    assert "email" in result.still_missing


def test_consolidation_requires_matching_source():
    extractor = LLMFieldExtractor(api_key="test", base_url=None, model="test")
    extractor.session.request = Mock(return_value={
        "industry": {"source": 0, "value": "packaging", "snippet": "Boxes"},
        "email": {"source": 0, "value": "sales@nile.eg", "snippet": "Boxes"},
        "address": {"source": 8, "value": "Cairo", "snippet": "Cairo"},
        "city": {"source": 1, "value": "Cairo", "snippet": "Cairo"},
    })
    result = extractor.extract("Nile", "EG", ["industry", "email", "city", "address"], [
        ("https://directory.eg", "Boxes for sale", "search_snippets"),
        ("https://nile.eg", "Cairo sales@nile.eg " + "long text " * 500, "llm"),
    ])
    assert set(result) == {"industry", "city"}
    assert result["city"].source_url == "https://nile.eg"
    assert result["industry"].source_url == "https://directory.eg"
    extractor.session.request.assert_called_once()


def test_quota_shared_across_records_and_stages(monkeypatch):
    session = ProviderSession("test", None, "test")
    session.client = Mock()
    create = session.client.chat.completions.create
    create.side_effect = [
        RateLimitError("quota", response=httpx.Response(
            429, headers={"Retry-After": "25"}, request=httpx.Request("POST", "https://test.invalid")
        ), body=None),
        SimpleNamespace(usage=SimpleNamespace(prompt_tokens=20, completion_tokens=4),
                        choices=[SimpleNamespace(message=SimpleNamespace(content='{"ok":true}'))]),
    ]
    clock = Mock(return_value=10)
    monkeypatch.setattr("agents.enricher.integrations.llm.time", SimpleNamespace(monotonic=clock))
    assert session.request("judge", "a") == {}
    assert session.usage["rate_limits"] == 1
    session.usage.clear()
    assert session.request("extract", "b") == {}
    assert session.usage["quota_skips"] == 1
    assert create.call_count == 1
    clock.return_value = 35
    assert session.request("extract", "c") == {"ok": True}
    assert session.usage["prompt_tokens"] == 20
    assert session.usage["completion_tokens"] == 4


def test_skip_social_for_classification_with_enough_evidence():
    hits = [
        SearchHit(url=f"https://{host}/place/nile", title="Nile Pack",
                  snippet="Nile Pack manufactures corrugated cartons and supplies local businesses in Cairo. Tel: +201001234567")
        for host in ("wanderlog.com", "yalqa.com")
    ]
    pipeline = make_pipeline(hits)
    pipeline.extractor.session.api_key = "test"
    pipeline.extractor.session.request = Mock(return_value={
        "industry": {"source": 0, "value": "packaging", "snippet": "manufactures corrugated cartons"},
    })
    pipeline.social_tool.lookup = Mock(side_effect=AssertionError("Unexpected Facebook lookup"))
    record = job()
    record.known.pop("industry")
    record.missing_fields.append("industry")
    pipeline.enrich(record)
    pipeline.extractor.session.request.assert_called_once()


def test_worker_defers_batch_during_quota_cooldown(monkeypatch):
    from agents.enricher.runtime.worker import EnrichmentWorker

    queue, pipeline = Mock(), Mock()
    first, second = job(), job()
    second.company_id = 2
    queue.claim.return_value = [first, second]
    session = pipeline.extractor.session
    session.resume_at = 0
    monkeypatch.setattr("agents.enricher.runtime.worker.time", SimpleNamespace(monotonic=lambda: 10))

    def limited(record):
        session.resume_at = 70
        return SimpleNamespace(notes=["llm_rate_limited"], new_level="bronze")

    pipeline.enrich.side_effect = limited
    worker = EnrichmentWorker(queue, pipeline)
    assert worker.run_once() == 0
    assert worker.run_once() == 0
    queue.claim.assert_called_once()
    pipeline.enrich.assert_called_once_with(first)
    queue.defer_quota.assert_any_call(1, 60)
    queue.defer_quota.assert_any_call(2, 60)
    queue.complete.assert_not_called()
    queue.fail.assert_not_called()


def test_cache_rechecks_source_and_skips_failures(tmp_path, monkeypatch):
    def new_extractor():
        extractor = LLMFieldExtractor("test", None, "model")
        extractor.session.cache_path = tmp_path / "evidence.sqlite"
        extractor.session.cache_ttl = 60
        return extractor

    clock = Mock(return_value=100)
    monkeypatch.setattr("agents.enricher.integrations.llm.time", SimpleNamespace(time=clock))
    args = ("Nile", "EG", ["city"])
    sources = [("https://nile.eg", "Based in Cairo", "llm")]
    extractor = new_extractor()
    valid = {"city": {"value": "Cairo", "source": 0, "snippet": "Cairo"}}
    extractor.session.request = Mock(side_effect=[
        {}, {"city": {"value": "Giza", "source": 0, "snippet": "Giza"}}, valid,
    ])
    assert not extractor.extract(*args, sources)
    assert not extractor.extract(*args, sources)
    original = extractor.extract(*args, sources)
    assert original["city"].source_url == sources[0][0]
    second = new_extractor()
    second.session.request = Mock(return_value=valid)
    assert second.extract(*args, sources) == original
    second.session.request.assert_not_called()
    assert second.session.usage["extract_cache_hits"] == 1
    changed = [("https://other.eg", "Based in Cairo", "llm")]
    assert second.extract(*args, changed)["city"].source_url == changed[0][0]
    assert not second.extract(*args, [("https://nile.eg", "Based in Giza", "llm")])
    clock.return_value = 161
    assert second.extract(*args, sources) == original
    second.session.cache_ttl = 0
    assert second.extract(*args, sources) == original
    assert second.session.request.call_count == 4


def test_judge_cache_checks_candidate_order(tmp_path):
    from agents.enricher.integrations.candidate_judge import llm_judge_candidate

    session = ProviderSession("key", None, "model")
    session.cache_path = tmp_path / "evidence.sqlite"
    session.cache_ttl = 60
    session.request = Mock(return_value={"id": 0, "confidence": "high"})
    options = [dict(url=url, title="Nile", snippet="Cairo") for url in ("a", "b")]
    for candidates in (options, options, options[::-1]):
        result = llm_judge_candidate("Nile", "EG", "Cairo", candidates, session=session)
        assert result["url"] == candidates[0]["url"]
    assert session.request.call_count == 2
    assert session.usage["judge_cache_hits"] == 1


def test_http_connection_reuse_without_cookie_carryover(monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from agents.enricher.integrations.fetcher import PoliteFetcher
    from agents.enricher.integrations.search import SearxngSearchTool

    seen = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            seen.append((self.client_address, self.headers.get("Cookie")))
            body = b'{"results":[]}' if self.path.startswith("/search") else b""
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Set-Cookie", "id=company; Path=/")
            self.end_headers()
            self.wfile.write(body)

    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setattr("shared.safe_http.is_public", lambda address: True)      # the server of this test is on this computer
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        origin = f"http://127.0.0.1:{server.server_port}"
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        fetcher = PoliteFetcher(site_delay_seconds=0)
        # Explicitly inject a loopback transport only for this connection reuse test.
        import requests
        fetcher._local.http = requests.Session()
        search = SearxngSearchTool(base_url=origin, pause_seconds=0)
        try:
            fetcher.fetch(origin + "/first")
            fetcher.fetch(origin + "/second")
            search.search("first")
            search.search("second")
        finally:
            fetcher.http.close()
            search.http.close()
            server.shutdown()
            thread.join()
    assert len(seen) == 5
    assert seen[0] == seen[1] == seen[2]
    assert seen[3] == seen[4]
    assert all(cookie is None for _, cookie in seen)
