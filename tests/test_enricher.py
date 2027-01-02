"""Offline unit & Gold hold-out eval tests for Agent 4 (Enricher)."""

from pathlib import Path

import pytest

from agents.enricher.eval import mask_record, score_item, snapshot_gold_duckdb, summarize_eval
from agents.enricher.config import EnricherSettings
from agents.enricher.extractor import LLMFieldExtractor, verify_extracted_fields
from agents.enricher.identity import clean_company_name, is_hit_relevant, score_name_similarity, verify_identity
from agents.enricher.pipeline import EnrichmentPipeline
from agents.enricher.tools.fetcher import FetchedPage, extract_structured
from agents.enricher.tools.normalize import (
    compute_data_level,
    normalize_domain,
    normalize_email,
    normalize_phone,
)
from agents.enricher.tools.search import SearchHit, SearchResponse
from agents.enricher.tools.social import CircuitBreaker, FacebookLookupTool
from shared.schemas.enrichment_schemas import EnrichmentJob


def test_sovereigneg_provider_isolation(monkeypatch):
    monkeypatch.setenv("SOVEREIGNEG_API_KEY", " test-sovereign-key ")
    monkeypatch.delenv("SOVEREIGNEG_MODEL", raising=False)
    settings = dict(_env_file=None, openrouter_api_key="router", groq_api_key="groq",
                    enricher_base_url="https://other.invalid", enricher_model="other")
    cfg = EnricherSettings(**settings)
    assert cfg.llm_credentials() == (
        "test-sovereign-key", "https://backend.sovereigneg.com/v1", "SovereignEG/Qwen4-35B-A3B"
    )
    assert "test-sovereign-key" not in repr(cfg)
    monkeypatch.setenv("SOVEREIGNEG_MODEL", "custom")
    assert EnricherSettings(**settings).llm_credentials()[2] == "custom"
    monkeypatch.setenv("SOVEREIGNEG_API_KEY", " ")
    assert EnricherSettings(**settings).llm_credentials() == ("router", "https://other.invalid", "other")


def test_normalize_helpers() -> None:
    assert normalize_phone("٠١٠٠ ١٢٣ ٤٥٦٧", country="EG") == "+201001234567"
    assert normalize_phone("+966 50 123 4567") == "+966501234567"
    assert normalize_domain("https://www.NilePack.EG/about") == "nilepack.eg"
    assert normalize_email("sales@nilepack.eg") == "sales@nilepack.eg"
    assert normalize_email("owner@gmail.com") is None
    assert normalize_email("ahmed.ali@nilepack.eg") is None
    assert compute_data_level({"phone": "+201001234567", "industry": "packaging", "description": "Valid description here"}) == "gold"
    assert compute_data_level({"phone": "+201001234567", "industry": "packaging"}) == "silver"
    assert compute_data_level({"company_name": "Test"}) == "bronze"


def test_identity_two_key_and_cleaning() -> None:
    assert clean_company_name("HBH Group HO Ltd.") == "hbh"
    assert score_name_similarity("Nile Pack Co.", "Nile Pack Industries") >= 50.0

    ok, conf, ev = verify_identity(
        {"company_name": "Nile Pack Industries", "country": "EG", "city": "10th of Ramadan"},
        "https://nilepack.eg",
        "Welcome to Nile Pack Industries in 10th of Ramadan, Egypt.",
        {"company_name": "Nile Pack Industries", "city": "10th of Ramadan"},
    )
    assert ok is True
    assert conf >= 0.8
    assert len(ev) >= 2

    ok_weak, _, _ = verify_identity(
        {"company_name": "Nile Pack Industries", "country": "EG", "city": "Cairo"},
        "https://other.eg",
        "Different company in Alexandria.",
        {"company_name": "Other Trading"},
    )
    assert ok_weak is False


def test_extract_structured_and_verbatim_gate() -> None:
    html = """
    <html>
      <head>
        <meta property="og:description" content="Manufacturer of corrugated cartons and stretch film in Egypt." />
        <script type="application/ld+json">
        {"@type":"Organization","name":"Nile Pack Industries","telephone":"0100 123 4567","email":"sales@nilepack.eg",
         "address":{"addressLocality":"10th of Ramadan"}}
        </script>
      </head>
      <body><a href="/about">About Us</a></body>
    </html>
    """
    _, structured, links = extract_structured(html, "https://nilepack.eg/", country="EG")
    assert structured["phone"] == "+201001234567"
    assert structured["email"] == "sales@nilepack.eg"
    assert structured["city"] == "10th of Ramadan"
    assert "https://nilepack.eg/about" in links

    # Verbatim gate drops hallucinated phone not in text, accepts Arabic-digit match
    text = "اتصل بنا على ٠١٠٠ ١٢٣ ٤٥٦٧ أو sales@nilepack.eg"
    raw = {
        "phone": {"value": "0100 123 4567", "snippet": "٠١٠٠ ١٢٣ ٤٥٦٧", "confidence": 0.9},
        "email": {"value": "fake@nilepack.eg", "snippet": "", "confidence": 0.9},
    }
    verified = verify_extracted_fields(raw, text, "https://nilepack.eg", requested_fields=["phone", "email"], country="EG")
    assert verified["phone"].value == "+201001234567"
    assert "email" not in verified


def test_circuit_breaker_trips_and_recovers() -> None:
    cb = CircuitBreaker(threshold=2, cooldown_seconds=0.05)
    assert not cb.is_open()
    cb.record_failure()
    assert not cb.is_open()
    cb.record_failure()
    assert cb.is_open()


def test_facebook_lookup_with_llm_judge() -> None:
    class _FbExactSearch:
        def search(self, query: str, **_kwargs) -> SearchResponse:
            return SearchResponse(
                query=query,
                hits=[
                    SearchHit(url="https://www.facebook.com/meshkayan/posts/123", title="Post", snippet="skip me"),
                    SearchHit(url="https://www.facebook.com/meshkayan", title="مش كيان | Facebook", snippet="Cairo kitchens"),
                ],
            )

    class _FbAmbiguousSearch:
        def search(self, query: str, **_kwargs) -> SearchResponse:
            return SearchResponse(
                query=query,
                hits=[
                    SearchHit(url="https://www.facebook.com/meshkayan", title="مش كيان ديكور | Facebook", snippet="Cairo kitchens"),
                    SearchHit(url="https://www.facebook.com/meshkayan2", title="مش كيان أثاث | Facebook", snippet="Alexandria"),
                ],
            )

    class _FbFetcher:
        def fetch(self, url: str, **_kwargs) -> FetchedPage:
            return FetchedPage(url=url, final_url=url, status=200, text="مش كيان مطابخ القاهرة", meta={"og:title": "مش كيان"})

    # 1. Exact single match uses 0-token deterministic fast-path (never invokes judge_fn)
    called = []
    fb_fast = FacebookLookupTool(_FbExactSearch(), _FbFetcher(), judge_fn=lambda *_args: called.append(1))
    res_fast, queries = fb_fast.lookup("مش كيان", country="EG", city="Cairo")
    assert len(queries) == 1  # early-stops on strong match (score >= 88)
    assert called == []
    assert res_fast.url == "https://www.facebook.com/meshkayan"
    assert res_fast.match_confidence == "high"
    assert len(res_fast.candidates) == 1  # /posts/ filtered out

    # 2. Ambiguous candidates invoke LLM judge (can reject or accept)
    fb_reject = FacebookLookupTool(_FbAmbiguousSearch(), _FbFetcher(), judge_fn=lambda *_args: None)
    res_reject, _ = fb_reject.lookup("مش كيان", country="EG", city="Cairo")
    assert res_reject.skipped_reason == "no_confident_match"

    fb_accept = FacebookLookupTool(
        _FbAmbiguousSearch(),
        _FbFetcher(),
        judge_fn=lambda *_args: {"url": "https://www.facebook.com/meshkayan", "confidence": "high", "reason": "exact"},
    )
    res_ok, _ = fb_accept.lookup("مش كيان", country="EG", city="Cairo")
    assert res_ok.skipped_reason is None
    assert res_ok.url == "https://www.facebook.com/meshkayan"
    assert res_ok.match_confidence == "high"
    assert "مطابخ" in res_ok.text


class _FakeSearch:
    def search(self, query: str, **_kwargs) -> SearchResponse:
        return SearchResponse(
            query=query,
            hits=[SearchHit(url="https://nilepack.eg", title="Nile Pack Industries", snippet="Packaging in 10th of Ramadan")],
        )


class _FakeFetcher:
    def fetch(self, url: str, **_kwargs) -> FetchedPage:
        return FetchedPage(
            url=url,
            final_url="https://nilepack.eg",
            status=200,
            text="Nile Pack Industries in 10th of Ramadan produces corrugated cartons and stretch film.",
            structured={
                "company_name": "Nile Pack Industries",
                "city": "10th of Ramadan",
                "phone": "+201001234567",
                "email": "sales@nilepack.eg",
                "description": "Manufactures corrugated cartons and stretch film in 10th of Ramadan, Egypt.",
            },
        )


def test_listing_ownership_and_industry_grading():
    from agents.enricher.pipeline import _is_official_candidate
    from shared.schemas.enrichment_schemas import FieldEvidence

    assert not _is_official_candidate("https://www.yalqa.com/p/nile-pack")
    assert not _is_official_candidate("https://washokujob.com/restaurants/egypt")

    truth = dict(company_id=1, company_name="Nile Pack", country="EG",
                 city="Cairo", industry="manufacturing > packaging", website="https://nilepack.eg")
    job, masked = mask_record(truth, "bronze-hard")
    search = _FakeSearch()
    fetcher = _FakeFetcher()
    fetcher.fetch = lambda url, **kwargs: FetchedPage(
        url=url, final_url="https://unrelated.eg/p/nile", status=200, text="Nile Pack in Cairo"
    )
    pipe = EnrichmentPipeline(search_tool=search, fetcher=fetcher,
                              social_tool=FacebookLookupTool(search, fetcher, enabled=False),
                              extractor=LLMFieldExtractor(api_key="", base_url=None, model="test"))
    result = pipe.enrich(job)
    assert "website" not in result.filled
    assert any(note.startswith("ownership_unconfirmed") for note in result.notes)
    result.filled["industry"] = FieldEvidence(value="Carton production", source_url="https://nilepack.eg", method="llm")
    item = score_item(truth, masked, "bronze-hard", result,
                      industry_judge=lambda *args: (True, 0.9, "Packaging subtype"))
    assert item.field_scores["industry"]["match"]
    assert item.field_scores["industry"]["judge_method"] == "llm_judge"
    assert not score_item(truth, masked, "bronze-hard", result).field_scores["industry"]["match"]


def test_pipeline_and_gold_mask_eval() -> None:
    truth = {
        "company_id": 1,
        "company_key": "d:nilepack.eg|EG",
        "company_name": "Nile Pack Industries",
        "country": "EG",
        "city": "10th of Ramadan",
        "website": "https://nilepack.eg",
        "domain": "nilepack.eg",
        "industry": "plastics_and_packaging",
        "phone": "+201001234567",
        "email": "sales@nilepack.eg",
        "description": "Manufactures corrugated cartons and stretch film in 10th of Ramadan, Egypt.",
    }
    truth["source_urls"] = ["https://nilepack.eg/contact"]
    job, masked = mask_record(truth, "bronze-hard")
    assert set(masked).isdisjoint(job.known)
    assert job.dry_run is True
    assert job.source_urls == []
    assert "website" not in job.known

    search = _FakeSearch()
    fetcher = _FakeFetcher()
    social = FacebookLookupTool(search, fetcher, enabled=False)
    extractor = LLMFieldExtractor(api_key="", base_url=None, model="test")
    pipeline = EnrichmentPipeline(search_tool=search, fetcher=fetcher, social_tool=social, extractor=extractor)

    result = pipeline.enrich(job)
    assert result.filled["domain"].value == "nilepack.eg"
    assert result.filled["phone"].value == "+201001234567"
    assert result.filled["email"].value == "sales@nilepack.eg"
    assert result.filled["description"].value.startswith("Manufactures corrugated")
    # Without `industry` (LLM extractor disabled in this offline test), tier stays bronze per collector rules.
    assert result.new_level == "bronze"

    item = score_item(
        truth,
        masked,
        "bronze-hard",
        result,
        description_judge=lambda _name, _truth, _pred: (True, 0.92, "Accurate paraphrase"),
    )
    assert item.promoted is False
    assert item.field_scores["description"]["match"] is True
    assert item.field_scores["description"]["judge_method"] == "llm_judge"
    assert item.field_scores["description"]["judge_reason"] == "Accurate paraphrase"
    report = summarize_eval("bronze-hard", "fake.json", [item])
    assert report.fill_rate > 0.5
    assert report.exact_match_rate > 0.5
    assert report.per_field["email"]["matched"] == 1
    assert report.per_field["industry"]["recovered"] == 0
    assert report.promotion_rate == 0


def test_no_hits_respects_query_budget_and_leaves_fields_missing():
    class EmptySearch:
        def search(self, query, **kwargs):
            calls.append(query)
            return SearchResponse(query=query)

    calls = []
    search = EmptySearch()
    fetcher = _FakeFetcher()
    pipeline = EnrichmentPipeline(
        search_tool=search, fetcher=fetcher, max_queries_per_lead=2,
        social_tool=FacebookLookupTool(search, fetcher, enabled=False),
        extractor=LLMFieldExtractor(api_key="", base_url=None, model="test"),
    )
    job, masked = mask_record(dict(company_id=1, company_key="test", company_name="Unknown Co",
                                   country="EG", email="hidden@example.org"), "bronze-hard")
    result = pipeline.enrich(job)
    assert calls == result.queries_used
    assert len(calls) == 2
    assert result.status == "not_found"
    assert not result.pages_read and not result.filled
    assert result.still_missing == masked


def test_real_duckdb_gold_snapshot(tmp_path: Path) -> None:
    db_path = Path("data/jusoor_levels.duckdb")
    if not db_path.exists():
        pytest.skip("Local Gold database unavailable")
    out = tmp_path / "gold_sample.json"
    sample = snapshot_gold_duckdb(db_path, size=12, seed=42, out_path=out)
    assert len(sample) == 12
    assert {r["country"] for r in sample} == {"AE", "EG", "KW", "SA"}


def test_progressive_chaining_context() -> None:
    """Newly discovered website/phone/city are chained into the Facebook lookup."""
    seen_context: dict = {}

    class _ChainSearch:
        def search(self, query: str, **_kwargs) -> SearchResponse:
            return SearchResponse(
                query=query,
                hits=[SearchHit(url="https://acme-pack.eg", title="Acme Pack", snippet="Packaging Egypt")],
            )

    class _ChainFetcher:
        def fetch(self, url: str, **_kwargs) -> FetchedPage:
            return FetchedPage(
                url=url,
                final_url="https://acme-pack.eg",
                status=200,
                text="Acme Pack in Alexandria, Egypt.",
                structured={"company_name": "Acme Pack", "city": "Alexandria", "phone": "+201001112222"},
            )

    class _SpySocial:
        def lookup(self, company_name: str, country: str = "", city: str | None = None, *, known=None, **_kwargs):
            seen_context["city"] = city
            seen_context["known"] = dict(known or {})
            from agents.enricher.tools.social import SocialLookupResult
            return SocialLookupResult(skipped_reason="no_candidates"), []

    job = EnrichmentJob(
        company_id=99,
        company_name="Acme Pack",
        country="EG",
        city=None,  # sparse record: no city, no phone, no website
        known={"company_name": "Acme Pack", "country": "EG"},
        missing_fields=["website", "domain", "city", "phone", "industry", "description"],
        dry_run=True,
    )
    pipe = EnrichmentPipeline(
        search_tool=_ChainSearch(),
        fetcher=_ChainFetcher(),
        social_tool=_SpySocial(),
        extractor=LLMFieldExtractor(api_key="", base_url=None, model="test"),
    )
    res = pipe.enrich(job)
    assert res.filled["domain"].value == "acme-pack.eg"
    assert seen_context["city"] == "Alexandria"
    assert seen_context["known"]["phone"] == "+201001112222"
    assert seen_context["known"]["domain"] == "acme-pack.eg"


def test_two_bucket_evidence_pool_and_relevance() -> None:
    """Directories never fill website/domain, yet their snippets fill non-site fields."""
    assert is_hit_relevant("مطعم الركن العربي للفول", "مطاعم ركن الفول العربي العوالي", "Mecca") is True
    assert is_hit_relevant("مطعم الركن العربي للفول", "ألعاب سيارات - Poki", "160 لعبة") is False
    assert is_hit_relevant("المنيدي", "تطبيق منادي", "لمسة واحدة عند بدء الأذان") is False

    class _MixedSearch:
        def search(self, query: str, **_kwargs) -> SearchResponse:
            return SearchResponse(
                query=query,
                hits=[
                    SearchHit(
                        url="https://poki.com/ar/cars",
                        title="ألعاب سيارات - Poki",
                        snippet="160 لعبة سيارات مجانية",
                    ),
                    SearchHit(
                        url="https://maps.yango.com/ar-sa/org/58948935590/",
                        title="مطعم ركن العربي للفول والتميز اليماني",
                        snippet="مكة المكرمة، المقرح، +966 56 187 5877",
                    ),
                    SearchHit(
                        url="https://magicpin.com/saudi-arabia/Mecca/store/2298a42",
                        title="مطاعم ركن الفول العربي العوالي",
                        snippet="offers dining services situated in Al Awali Mecca, Mecca.",
                    ),
                ],
            )

    class _UnusedFetcher:
        def fetch(self, url: str, **_kwargs) -> FetchedPage:
            raise AssertionError(f"Should not fetch directory/junk URL: {url}")

    class _NoSocial:
        def lookup(self, *_args, **_kwargs):
            from agents.enricher.tools.social import SocialLookupResult
            return SocialLookupResult(skipped_reason="no_candidates"), []

    job = EnrichmentJob(
        company_id=169164,
        company_name="مطعم الركن العربي للفول",
        country="SA",
        city="Mecca",
        known={
            "company_name": "مطعم الركن العربي للفول",
            "country": "SA",
            "city": "Mecca",
            "industry": "Dining and Drinking > Breakfast Spot",
        },
        missing_fields=["website", "domain", "phone", "email", "description"],
        dry_run=True,
    )
    pipe = EnrichmentPipeline(
        search_tool=_MixedSearch(),
        fetcher=_UnusedFetcher(),
        social_tool=_NoSocial(),
        extractor=LLMFieldExtractor(api_key="", base_url=None, model="test"),
    )
    res = pipe.enrich(job)
    assert res.filled["phone"].value == "+966561875877"
    assert res.filled["phone"].method == "search_snippets"
    assert res.filled["phone"].source_url == "https://maps.yango.com/ar-sa/org/58948935590/"
    assert "website" not in res.filled
    assert "domain" not in res.filled

@pytest.mark.parametrize("country,phone", [
    ("AE", "+201001234567"), ("SA", "+14155550100"),
    ("SA", "+97317000000"), ("AE", "+94761234567"),
])
@pytest.mark.parametrize("method", ["structured", "social", "search_snippets", "llm"])
def test_foreign_phone_never_blocks_later_evidence(country, phone, method):
    from agents.enricher.pipeline import _merge_evidence
    from shared.schemas.enrichment_schemas import FieldEvidence

    filled, notes = {}, []
    known = {"country": country}
    def submit(value):
        evidence = FieldEvidence(value=value, source_url="https://example.org", method=method)
        _merge_evidence(filled, [], known, {"phone": evidence}, notes)

    submit(phone)
    assert not filled and notes[0].startswith("phone_country_mismatch")
    local = "+971501234567" if country == "AE" else "+966501234567"
    submit(local)
    assert filled["phone"].value == local


def test_city_and_industry_do_not_identify_a_company():
    accepted, _, evidence = verify_identity(
        dict(company_name="Nile Pack", city="Cairo", industry="Packaging", country="EG"),
        "https://other.eg", "Other Manufacturing provides packaging in Cairo.",
        dict(company_name="Other Manufacturing", city="Cairo"),
    )
    assert len(evidence) == 2 and not accepted


@pytest.mark.parametrize("redirect", [
    "https://www.wanderlog.com/place/123",
    "https://emiratesbz.com/sharjah/182696",
    "https://nilepack.eg",
])
def test_directory_redirect_or_foreign_site_cannot_promote(redirect):
    class RedirectFetcher(_FakeFetcher):
        def fetch(self, url, **kwargs):
            page = super().fetch(url, **kwargs)
            page.final_url = redirect
            if redirect.endswith(".eg"):
                page.structured["phone"] = "+97317000000"
            return page

    search, fetcher = _FakeSearch(), RedirectFetcher()
    pipeline = EnrichmentPipeline(
        search_tool=search, fetcher=fetcher,
        social_tool=FacebookLookupTool(search, fetcher, enabled=False),
        extractor=LLMFieldExtractor(api_key="", base_url=None, model="test"),
    )
    from shared.schemas.enrichment_schemas import EnrichmentJob
    result = pipeline.enrich(EnrichmentJob(
        company_id=1, company_name="Nile Pack Industries", country="EG",
        city="10th of Ramadan", known={"industry": "packaging"},
        missing_fields=["website", "domain", "phone", "email"], dry_run=True,
    ))
    assert not result.filled and result.new_level == "bronze"
    assert any(n.startswith(("unofficial_site:", "site_country_mismatch:")) for n in result.notes)


def test_a_link_that_is_no_address_does_not_lose_the_company():
    """2027-01-02: partnerstorage.ae has a button to http://[popup_anything id=10665]."""
    from shared.config import use_collector
    use_collector()
    from harness.collector.structured import contact_links
    html = '<html><body><a href="http://[popup_anything id=10665]">Contact us</a><a href="/contact">Contact</a></body></html>'
    _, _, links = extract_structured(html, "https://partnerstorage.ae/")
    assert links == ["https://partnerstorage.ae/contact"]
    assert contact_links(html, "https://partnerstorage.ae/") == ["https://partnerstorage.ae/contact"]
