"""Deterministic checks for progressive discovery. No provider access."""

from unittest.mock import Mock

import pytest

from agents.enricher import factory
from agents.enricher.config import EnricherSettings
from agents.enricher.integrations.fetcher import FetchedPage
from agents.enricher.integrations.search import SearchHit, SearchResponse
from agents.enricher.integrations.social import SocialLookupResult
from agents.enricher.runtime.writer import DryRunWriter, PostgresWriter
from agents.enricher.workflow.adaptive import AdaptivePipeline
from agents.enricher.workflow.context import CompanyContext
from agents.enricher.workflow.extractor import LLMFieldExtractor
from shared.schemas.enrichment_schemas import EnrichmentJob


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
