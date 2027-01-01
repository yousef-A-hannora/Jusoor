"""Deterministic checks for progressive discovery. No provider access."""

from unittest.mock import Mock

import pytest

from agents.enricher import factory
from agents.enricher.config import EnricherSettings
from agents.enricher.integrations.fetcher import FetchedPage
from agents.enricher.integrations.search import SearchHit, SearchResponse
from agents.enricher.integrations.social import FacebookLookupTool, SocialLookupResult
from agents.enricher.runtime.writer import DryRunWriter, PostgresWriter
from agents.enricher.workflow.adaptive import AdaptivePipeline
from agents.enricher.workflow.context import CompanyContext
from agents.enricher.workflow.extractor import LLMFieldExtractor
from agents.enricher.workflow.planner import next_action
from agents.enricher.workflow.ranking import score_candidate
from shared.schemas.enrichment_schemas import EnrichmentJob, FieldEvidence


def setup_case():
    job = EnrichmentJob(
        company_id=1, company_name="Nile Pack", country="EG", city="Cairo",
        known={"industry": "packaging"}, missing_fields=["phone", "domain"], dry_run=True,
    )
    social = Mock()
    social.lookup.return_value = SocialLookupResult(skipped_reason="no_candidates"), []
    pipe = AdaptivePipeline(search_tool=Mock(), fetcher=Mock(), social_tool=social,
                            extractor=LLMFieldExtractor("", None, "test"), max_queries_per_lead=2)
    return pipe, job


def test_discovered_email_guides_search_before_fetch():
    pipe, job = setup_case()
    directory = SearchHit("https://mapcarta.com/nile", "Nile Pack", "Contact sales@nilepack.eg")
    site = SearchHit("https://nilepack.eg", "Nile Pack", "Packaging")
    pipe.search_tool.search.side_effect = [
        SearchResponse(query="one", hits=[directory]), SearchResponse(query="two", hits=[site]),
    ]
    pipe.fetcher.fetch.return_value = FetchedPage(
        url=site.url, final_url=site.url, status=200, text="Nile Pack in Cairo",
        structured={"phone": "+201001234567", "company_name": "Nile Pack"},
    )
    result = pipe.enrich(job)
    assert result.queries_used[1].startswith("site:nilepack.eg")
    assert result.filled["domain"].value == "nilepack.eg"
    assert result.filled["phone"].source_url == site.url
    assert "email" not in result.filled
    assert job.known == {"industry": "packaging"}
    pipe.social_tool.lookup.assert_not_called()


def test_candidate_can_guide_search_without_becoming_a_fact():
    pipe, job = setup_case()
    listing = SearchHit("https://mapcarta.com/nile", "Nile Pack", "Phone: +201001234567")
    pipe.search_tool.search.return_value = SearchResponse(query="q", hits=[listing])
    result = pipe.enrich(job)
    assert "+201001234567" in result.queries_used[1]
    assert len(result.queries_used) == 2
    assert not result.filled and result.new_level == "bronze"
    pipe.fetcher.fetch.assert_not_called()


def test_failed_known_site_reopens_discovery():
    pipe, job = setup_case()
    job.known["website"] = "https://expired.eg"
    pipe.fetcher.fetch.return_value = FetchedPage(url="https://expired.eg", final_url="https://expired.eg",
                                                  status=403, blocked=True)
    pipe.search_tool.search.return_value = SearchResponse(query="q", hits=[])
    result = pipe.enrich(job)
    assert [a["action"] for a in result.action_trace][:2] == ["visit", "search"]
    assert not result.filled


def test_same_host_cannot_corroborate():
    _, job = setup_case()
    c = CompanyContext(job)
    for suffix in ("one", "two"):
        c.observe("https://directory.eg/" + suffix, "Phone: +201001234567", "search_snippets")
    assert c.hint("phone") == "+201001234567" and not c.filled
    c.observe("https://other.eg/nile", "Phone: +201001234567", "search_snippets")
    assert c.filled["phone"].value == "+201001234567"


def test_early_semantic_result_guides_next_search_once():
    pipe, job = setup_case()
    job.known.clear()
    job.missing_fields = ["industry", "phone"]
    hits = [SearchHit(f"https://mapcarta.com/{n}", "Nile Pack", f"Nile Pack makes cartons in plant {n}")
            for n in range(3)]
    pipe.search_tool.search.return_value = SearchResponse(query="q", hits=hits)
    pipe.extractor.session.api_key = "offline"
    pipe.extractor.session.request = Mock(return_value={
        "industry": {"value": "Packaging", "source": 0, "snippet": "makes cartons"}
    })
    result = pipe.enrich(job)
    assert "Packaging" in result.queries_used[1]
    assert result.action_trace[2]["reason"] == "industry hint"
    pipe.extractor.session.request.assert_called_once()
    assert result.new_level == "bronze"


def test_shared_parent_and_equal_conflicts():
    _, job = setup_case()
    c = CompanyContext(job)
    for host in ("a.listing.com.eg", "b.listing.com.eg"):
        c.observe("https://" + host, "Phone: +201001234567", "search_snippets")
    assert "phone" not in c.filled
    c.observe("https://another.eg", "Phone: +201001234567", "search_snippets")
    assert "phone" in c.filled
    for host in ("first.eg", "second.eg"):
        c.observe("https://" + host, "Phone: +201001234568", "search_snippets")
    assert "phone" not in c.filled and c.conflicts
    c.observe("https://nilepack.eg", "Phone: +201001234568", "structured")
    assert c.filled["phone"].value == "+201001234568"


def test_late_extraction_requires_new_page_and_only_missing_promotion_fields():
    from agents.enricher.workflow.planner import next_action, follow_up_sources

    _, job = setup_case()
    job.missing_fields = ["phone", "description", "address"]
    c = CompanyContext(job)
    text = "Nile Pack in Cairo makes heavy duty cartons for businesses. " * 3
    c.observe("https://directory.eg", text, "search_snippets")
    c.extraction_count = c.extracted_through = 1
    c.observe("https://nilepack.eg", text, "structured", {"phone": "+201001234567"})
    assert not follow_up_sources(c)
    c.observe("https://nilepack.eg/about", "New packaging technology. " * 6, "structured")
    assert next_action(c, 0, 0, True).kind == "extract"
    assert [src[0] for src in follow_up_sources(c)] == ["https://nilepack.eg/about"]
    c.extraction_count = 2
    assert next_action(c, 0, 0, True) is None


def test_listing_cannot_prove_ownership_with_its_own_email():
    _, job = setup_case()
    c = CompanyContext(job)
    c.observe("https://listings.eg/company", "Email: info@listings.eg", "search_snippets")
    assert not c.ownership_hint("https://listings.eg")
    assert c.ownership_hint("https://nilepack.eg") == "brand domain"


def test_second_pass_only_sends_new_social_text_for_missing_description():
    pipe, job = setup_case()
    pipe.max_queries_per_lead = 3
    job.known.clear()
    job.missing_fields = ["industry", "description", "phone"]
    hits = [SearchHit(f"https://mapcarta.com/{n}", "Nile Pack", f"Nile Pack makes cartons in plant {n}")
            for n in range(3)]
    pipe.search_tool.search.return_value = SearchResponse(query="q", hits=hits)
    page = "Nile Pack manufactures corrugated boxes for food exporters in Cairo. " * 3
    pipe.social_tool.lookup.return_value = SocialLookupResult(
        url="https://facebook.com/nilepack", text=page + " Phone: +201001234567"
    ), []
    pipe.extractor.session.api_key = "offline"
    pipe.extractor.session.request = Mock(side_effect=[
        {"industry": {"value": "Packaging", "source": 0, "snippet": "makes cartons"}},
        {"description": {"value": page[:66], "source": 0, "snippet": "corrugated boxes"}},
    ])
    result = pipe.enrich(job)
    assert result.new_level == "gold"
    assert pipe.extractor.session.request.call_count == 2
    prompt = pipe.extractor.session.request.call_args.args[1]
    assert "['description']" in prompt and "plant 0" not in prompt
    assert result.filled["description"].source_url == "https://facebook.com/nilepack"


def test_secondary_phone_needs_independent_support():
    _, job = setup_case()
    c = CompanyContext(job)
    c.observe("https://nilepack.eg", "Fax: +201001234560 Phone: +201001234561 Mobile: +201001234562", "structured")
    assert c.filled["phone"].value == "+201001234561"
    assert len(c.observations["phone"]) == 2
    c.observe("https://shop.nilepack.eg", "Mobile: +201001234562", "search_snippets")
    assert c.filled["phone"].value == "+201001234561"
    c.observe("https://directory.eg", "Mobile: +201001234562", "search_snippets")
    assert c.filled["phone"].value == "+201001234562"


def test_website_search_after_promotion_stays_bounded():
    pipe, job = setup_case()
    job.known.update(phone="+201001234561", description="Packaging manufacturer in Cairo")
    pipe.search_tool.search.return_value = SearchResponse(query="web", hits=[
        SearchHit("https://mapcarta.com/nile", "Nile Pack", "Nile Pack website https://nilepack.eg")
    ])
    pipe.fetcher.fetch.return_value = FetchedPage(
        url="https://nilepack.eg", final_url="https://nilepack.eg", status=200,
        text="Nile Pack in Cairo", structured={"company_name": "Nile Pack"})
    result = pipe.enrich(job)
    assert result.filled["domain"].value == "nilepack.eg"
    assert len(result.queries_used) == 1
    assert result.action_trace[0]["reason"] == "official website"


@pytest.mark.parametrize("dry_run,dsn,writer_type", [
    (True, "postgresql://test.invalid/db", DryRunWriter),
    (False, "", DryRunWriter),
    (False, "postgresql://test.invalid/db", PostgresWriter),
])
def test_factory_uses_adaptive_workflow_and_safe_writer(monkeypatch, tmp_path, dry_run, dsn, writer_type):
    cfg = EnricherSettings(
        _env_file=None, output_dir=str(tmp_path), jusoor_pg_dsn=dsn,
        sovereigneg_api_key="", openrouter_api_key="", groq_api_key="",
        max_pages_per_site=2, max_queries_per_lead=5,
    )
    monkeypatch.setattr(factory, "get_enricher_settings", lambda: cfg)
    cache = Mock()
    monkeypatch.setattr(factory, "SqliteQueryCache", cache)

    pipeline = factory.build_pipeline(dry_run=dry_run)

    assert isinstance(pipeline, AdaptivePipeline)
    assert isinstance(pipeline.writer, writer_type)
    assert pipeline.max_pages_per_site == 2
    assert pipeline.max_queries_per_lead == 5
    cache.assert_called_once_with(tmp_path / "query_cache.sqlite")
    assert pipeline.extractor.session.cache_path == tmp_path / "evidence.sqlite"


def test_ranked_discovery_skips_directory_competitor_and_duplicate_contact():
    search, fetcher = Mock(), Mock()
    contact = "https://deltaworkshop.eg/contact"
    hits = [
        SearchHit("https://www.bizmideast.com/eg/delta", "Delta Workshop Cairo", "+201001234567"),
        SearchHit("https://otherbrand.eg/contact", "OtherBrand in Cairo", "Delta Workshop in Cairo"),
        SearchHit("https://deltaworkshop.eg/blog", "Delta Workshop Cairo", ""),
        SearchHit(contact, "Delta Workshop Cairo", "Phone +201001234567"),
        SearchHit(contact + "/?utm_source=search", "Delta Workshop Cairo", ""),
    ]
    search.search.return_value = SearchResponse("test", hits)
    fetcher.fetch.side_effect = lambda url, **kw: FetchedPage(url, url, 503, error="offline")
    pipeline = AdaptivePipeline(
        search_tool=search, fetcher=fetcher, exploratory_limit=2, max_queries_per_lead=2,
        social_tool=FacebookLookupTool(search, fetcher, enabled=False),
        extractor=LLMFieldExtractor("", None, "offline"),
    )
    record = EnrichmentJob(company_id=44, company_name="Delta Workshop", country="EG", city="Cairo",
                           known={"phone": "+201001234567"}, missing_fields=["website", "email"], dry_run=True)
    result = pipeline.enrich(record)
    visits = [a for a in result.action_trace if a["action"] == "visit"]
    assert [v["target"] for v in visits] == [contact, "https://deltaworkshop.eg/blog"]
    assert visits[0]["candidate_ranking"]["signals"]["phone"] == 50
    assert visits[0]["candidate_ranking"]["field_relevance_score"] == 100
    assert result.url_records[0]["ranking"]["decision"] == "evidence only"
    assert result.url_records[1]["ranking"]["decision"] == "low identity"
    assert not result.verification["website_verified"]


def test_internal_priority_changes_after_email_fill():
    job = EnrichmentJob(company_id=45, company_name="Delta", country="EG",
                        missing_fields=["description", "email"], dry_run=True)
    c = CompanyContext(job)
    c.accepted_site = "delta.eg"
    c.links = ["https://delta.eg/about", "https://delta.eg/اتصل-بنا"]
    assert next_action(c, 1, 3, False).target == c.links[1]
    c.filled["email"] = FieldEvidence(value="info@delta.eg", source_url=c.links[1], method="structured",
                                      confidence=0.9)
    assert next_action(c, 1, 3, False).target == c.links[0]


def test_arabic_listing_can_rank_high_without_website_ownership():
    job = EnrichmentJob(company_id=46, company_name="مخبز الوفاء", country="SA", city="Unayzah",
                        known={"phone": "+966501234567"}, missing_fields=["address"], dry_run=True)
    score = score_candidate(CompanyContext(job), "https://reviewsaudi.com/list",
                            "مَخبز الوفاء", "Unaizah +966 50 123 4567")
    assert score["identity_match_score"] == 95
    assert score["decision"] == "evidence only"


def test_other_city_and_weak_snippets_do_not_supply_company_descriptions():
    job = EnrichmentJob(company_id=47, company_name="Delta Taxi", country="SA", city="Riyadh",
                        known={"domain": "deltataxi.com"}, missing_fields=["description"], dry_run=True)
    c = CompanyContext(job)
    other_branch = score_candidate(c, "https://deltataxiksa.com", "Delta Taxi KSA", "Transfers in Jeddah")
    assert other_branch["decision"] == "alternate domain with conflicting city"
    assert not other_branch["allow_snippet_text"]
    assert not score_candidate(c, "https://youtube.com/@DeltaTaxiAI", "Delta Taxi AI")["allow_snippet_text"]
    assert score_candidate(c, "https://maps.yango.com/org/123", "Delta Taxi", "Riyadh")["allow_snippet_text"]


def test_alias_learned_from_search_cannot_confirm_its_own_alternate_domain():
    job = EnrichmentJob(company_id=48, company_name="النور للسيارات", country="SA", city="الدمام",
                        known={"domain": "cars.sa", "phone": "+966501234567"}, missing_fields=["email"])
    c = CompanyContext(job)
    c.alias = "Alnoor Clean"
    url = "https://alnoor-clean.com"
    score = score_candidate(c, url, "النور للتنظيف", "الدمام")
    assert score["decision"] == "unconfirmed alias on alternate domain"
    assert not score["allow_snippet_text"]
    assert score_candidate(c, url, "النور للسيارات", "الدمام +966501234567")["decision"] == "eligible"


def test_exploratory_visit_does_not_accept_unowned_fields():
    url = "https://workshop-cairo.net"
    search, fetcher = Mock(), Mock()
    search.search.return_value = SearchResponse("query", [SearchHit(url, "Delta Workshop", "Cairo")])
    fetcher.fetch.return_value = FetchedPage(
        url,
        url,
        200,
        text="Delta Workshop in Cairo",
        structured={"company_name": "Delta Workshop", "phone": "+201001234567"},
    )
    job = EnrichmentJob(
        company_id=42,
        company_name="Delta Workshop",
        country="EG",
        city="Cairo",
        missing_fields=["website", "phone"],
        dry_run=True,
    )
    for budget in (0, 1):
        fetcher.reset_mock()
        pipeline = AdaptivePipeline(
            search_tool=search,
            fetcher=fetcher,
            social_tool=FacebookLookupTool(search, fetcher, enabled=False),
            extractor=LLMFieldExtractor("", None, "disabled"),
            max_queries_per_lead=1,
            max_pages_per_site=1,
            exploratory_limit=budget,
        )
        result = pipeline.enrich(job)
        assert fetcher.fetch.call_count == budget
        assert not result.filled
        if budget:
            assert result.url_records[-1]["decision"]["ownership"] is None
            assert result.url_records[-1]["decision"]["decision"] == "rejected"


def test_exploration_order_preserves_strong_candidates_and_page_cap():
    job = EnrichmentJob(company_id=42, company_name="Delta Workshop", country="EG", city="Cairo",
                        missing_fields=["website"], dry_run=True)
    ctx = CompanyContext(job, exploratory_limit=3)
    strong = "https://deltaworkshop.eg"
    higher = "https://higher.net"
    lower = "https://lower.net"
    for site in (lower, higher, strong):
        ctx.offer_site(site)
    ctx.candidates[lower] = [("Delta Workshop", "Egypt")]
    ctx.candidates[higher] = [("Delta Workshop", "Cairo")]
    ctx.queries.append("Delta Workshop Egypt")
    assert next_action(ctx,1,3,False).target == strong
    ctx.visited.add(strong)
    ctx.site_attempts = 1
    assert next_action(ctx,1,3,False).target == higher
    assert next_action(ctx,1,1,False) is None
