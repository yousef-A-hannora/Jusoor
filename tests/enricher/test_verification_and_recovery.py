"""All inputs are synthetic. No DNS, external sites, model provider or database."""

import socket
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agents.enricher.evaluation.reference_fields import description, evaluate, industry, web
from agents.enricher.integrations.fetcher import (
    FetchedPage,
    PoliteFetcher,
    extract_structured,
)
from agents.enricher.integrations.llm import ProviderSession
from agents.enricher.integrations.search import (
    SearchHit,
    SearchResponse,
    SearxngSearchTool,
)
from agents.enricher.integrations.social import FacebookLookupTool, SocialLookupResult
from agents.enricher.rules.urls import public_addresses, resolve
from agents.enricher.rules.verification import decide, email_kind, phone_info
from agents.enricher.workflow.adaptive import AdaptivePipeline
from agents.enricher.workflow.context import CompanyContext
from agents.enricher.workflow.discovery import alternatives, domains, forms
from agents.enricher.workflow.extractor import LLMFieldExtractor
from agents.enricher.workflow.planner import next_action
from benchmarks.archive.freeze import inputs
from shared.schemas.enrichment_schemas import EnrichmentJob


def sample(**kwargs):
    job = EnrichmentJob(
        company_id=9,
        company_name="Delta Workshop",
        country="EG",
        city="Cairo",
        dry_run=True,
        missing_fields=["website", "domain", "phone", "industry", "description", "email"],
    )
    return job.model_copy(update=kwargs)


def pipeline(hits=(), limit=3, **options):
    search, fetch = Mock(), Mock()
    search.search.return_value = SearchResponse("test", hits=list(hits))
    return AdaptivePipeline(
        search_tool=search,
        fetcher=fetch,
        social_tool=FacebookLookupTool(search, fetch, enabled=False),
        extractor=LLMFieldExtractor("", None, "offline"),
        max_queries_per_lead=limit,
        **options,
    )


@pytest.mark.parametrize(
    "raw",
    [
        "http:///go/v1/bad",
        "/go/v1/no-origin",
        "http://user:secret@site.eg",
        "ftp://foo.co",
        "https://bad..com",
        "https://foo.com:7443",
        "http://[::1]/",
        "http://169.254.169.254/",
        "https://127.1",
        "https://127.0.0.1",
        "http://localhost",
        "https://0x7f000001",
        "https://evil.test\\@foo.com",
    ],
)
def test_invalid(raw):
    record = resolve(raw)
    assert not record.resolved_url
    assert record.raw_url == ('[sensitive URL withheld]' if 'secret@' in raw else raw)


def test_redirect_and_idna():
    link = resolve(
        "https://l.facebook.com/l.php?u=https%253A%252F%252Fshop.abc.com.eg%252Fabout%253Futm_source%253Dfb&amp;x=1"
    )
    assert link.canonical_url == "https://shop.abc.com.eg/about" and link.registered_domain == "abc.com.eg"
    assert resolve("../about", "https://abc.com.eg/en/contact").resolved_url == "https://abc.com.eg/about"
    assert resolve("//bücher.de").canonical_url == "https://xn--bcher-kva.de"
    assert resolve("https://www.google.com/url?q=https%3A%2F%2Fsite.eg%2Fa").registered_domain == "site.eg"
    assert not resolve("https://www.google.com/url?q=http%3A%2F%2F127.0.0.1").resolved_url


def test_mixed_dns(monkeypatch):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **kw: [(0, 0, 0, "", (host, 443)) for host in ("8.8.8.8", "10.1.1.1")],
    )
    with pytest.raises(OSError):
        public_addresses("host.test", 443)


def test_unsafe_redirect():
    client = PoliteFetcher()
    client._allowed_by_robots = Mock(return_value=True)
    client.http.get = Mock(
        return_value=SimpleNamespace(
            is_redirect=True, headers={"Location": "http://127.0.0.1/secrets"}, status_code=302
        )
    )
    assert client.fetch("https://delta.eg").blocked
    assert client.http.get.call_count == 1
    assert not client.http.get.call_args.kwargs["allow_redirects"]


def test_unresponsive_and_unresolved_not_cached():
    cache = Mock()
    cache.get.return_value = None
    s = SearxngSearchTool(cache=cache, pause_seconds=0)
    s.http.get = Mock()
    s.http.get.return_value.json.side_effect = [
        {"results": [], "unresponsive_engines": [["brave", "suspended"]]},
        {"results": [{"url": "http:///go/v1/broken", "engine": "bing"}]},
    ]
    assert s.search("a").unavailable
    r = s.search("a")
    assert not r.hits and r.unresolved[0]["original_source_provider"] == "bing"
    cache.set.assert_not_called()


def test_name_variants():
    c = CompanyContext(sample(company_name="DeltaTravel-EG LLC"))
    assert forms(c.job.company_name, "EG")[-1] == "Delta Travel"
    assert forms("أَهْلًا", "EG")[-1] == "اهلا"
    assert "Delta Travel Egypt" in list(alternatives(c))
    assert "deltatravel-eg.com" in domains(c.job.company_name, "EG")
    assert not domains("Company", "SA")
    assert "deltatravel.com.kw" in domains("DeltaTravel", "KW")


def test_contact_metadata():
    assert phone_info("01001234567", "EG")["value"] == "+201001234567"
    assert phone_info("+971501234567", "EG")["country_review"]
    assert not phone_info("123", "KW")["valid"]
    assert email_kind("info@gmail.com", None) == "free"
    assert email_kind("info@foo.eg", "example.ae") == "third_party_review"
    assert email_kind("info@example.org", None) == "invalid"


def test_zero_confidence_blocks_verified_tier():
    c = CompanyContext(
        sample(known={"industry": "Packaging", "description": "Corrugated boxes for exporters in Egypt"})
    )
    for domain in ("directory.eg", "www.directory.eg", "index.eg"):
        c.observe("https://" + domain, "Tel: +201001234567", "search_snippets")
    assert c.filled["phone"]
    assert len(c.claims[0]["supporting_evidence_ids"]) == 1
    assert decide(c)["completeness"] == "gold"
    assert decide(c)["proposed_tier"] == "bronze" and not decide(c)["promotion_allowed"]
    c.observe("https://index.eg", "Tel: +201001234567", "search_snippets")
    assert len(c.claims) == 3


@pytest.mark.parametrize(
    ("known_phone", "source", "promotion_allowed"),
    [
        ("01001234567", "https://delta.eg/contact", True),
        ("+201012345678", "https://delta.eg/contact", False),
        ("01001234567", "https://directory.eg/delta", False),
    ],
)
def test_promotion_checks_existing_phone_against_official_site(known_phone, source, promotion_allowed):
    c = CompanyContext(sample(tier="silver", known={
        "phone": known_phone,
        "website": "https://delta.eg",
        "industry": "Packaging",
        "description": "Corrugated boxes for exporters in Egypt",
    }))
    c.accepted_site = "delta.eg"
    c.confidence = 0.9
    c.signals = ["known domain", "company name appears on page"]
    c.observe(source, "Tel: +201001234567", "structured")
    assert not c.filled
    result = decide(c)
    assert result["completeness"] == "gold"
    assert result["promotion_allowed"] is promotion_allowed


def test_invalid_provenance_excluded():
    c = CompanyContext(sample())
    c.observe("http:///go/v1/test", "Phone: +201001234567", "social")
    assert not c.claims and not c.sources and not c.filled
    assert c.urls[0]["resolution_status"] == "unresolved"


def test_pivot_and_handle():
    c = CompanyContext(sample())
    c.queries.append("Delta Workshop Cairo Egypt")
    c.pages.append("https://facebook.com/DeltaWorkshops")
    c.observe(c.pages[0], "Delta Workshop phone +201001234567", "social")
    for reason in ("phone pivot", "local phone pivot", "social handle pivot"):
        a = next_action(c, 8, 3, False)
        assert a.reason == reason and a.target not in c.queries
        c.queries.append(a.target)
        c.trace.append({"reason": a.reason})
    assert "DeltaWorkshops" in c.queries[-1]


def test_provider_retry(monkeypatch):
    s = ProviderSession("fake", None, "offline")
    s.client = Mock()
    s.retries = 1
    monkeypatch.setattr("agents.enricher.integrations.llm.time.sleep", lambda _: None)
    s.client.chat.completions.create.side_effect = [
        SimpleNamespace(usage=None, choices=[SimpleNamespace(message=SimpleNamespace(content=v))])
        for v in ("bad", '{"ok":1}')
    ]
    assert s.request("extract", "test") == {"ok": 1}
    assert s.calls[0]["error"] == "invalid_json" and s.calls[1]["tokens"] is None and s.calls[1]["retry"] == 1


def test_failure_and_budget():
    p = pipeline(limit=3)
    p.search_tool.search.return_value = SearchResponse("test", unavailable=True)
    res = p.enrich(sample())
    assert res.execution_status == "provider_error" and len(res.queries_used) == 1
    assert not pipeline(max_seconds=0).enrich(sample()).queries_used
    item = pipeline(limit=2).enrich(sample(company_name="DeltaTravel-EG"))
    assert len(set(item.queries_used)) == 2 and "Delta Travel" in item.queries_used[1]


@pytest.mark.parametrize("bad", ["parked", "branch", "name", None])
def test_domain_probe_requires_evidence(bad):
    p = pipeline(max_domains=1, limit=1)
    u = "https://deltaworkshop.com.eg"
    p.fetcher.fetch.return_value = FetchedPage(
        u,
        u,
        200,
        text="Delta Workshop "
        + ("Cairo" if bad != "branch" else "Giza")
        + (" buy this domain" if bad == "parked" else ""),
        structured={
            "company_name": "Gamma Electric" if bad == "name" else "Delta Workshop",
            "city": "Giza" if bad == "branch" else "Cairo",
            "phone": "+201001234567",
        },
    )
    r = p.enrich(sample())
    assert ("website" in r.filled) == (bad is None)
    assert p.fetcher.fetch.call_count == 1


def test_social_email_pivot():
    p = pipeline([SearchHit("https://www.facebook.com/DeltaWorkshop", "Delta Workshop", "Cairo")], limit=1)
    p.social_tool.lookup = Mock(
        return_value=(
            SocialLookupResult(
                url="https://www.facebook.com/DeltaWorkshop",
                text="Delta Workshop in Cairo info@deltafoods.eg",
                match_confidence="high",
            ),
            [],
        )
    )
    url = "https://deltafoods.eg"
    p.fetcher.fetch.return_value = FetchedPage(
        url,
        url,
        200,
        text="Delta Workshop Cairo",
        structured={"company_name": "Delta Workshop", "email": "info@deltafoods.eg"},
    )
    result = p.enrich(sample())
    assert result.filled["domain"].value == "deltafoods.eg"
    assert result.verification["website_verified"]


def test_structured():
    meta, out, _ = extract_structured(
        '<link rel="canonical" href="/info"><a href="https://wa.me/201001234567">Chat</a>',
        "https://abc.eg",
        "EG",
    )
    assert meta["canonical"] == "https://abc.eg/info" and out["phone"] == "+201001234567"


def test_blinding():
    row = dict(
        company_id=1,
        company_key="d:hidden.eg",
        company_name="Test",
        country="EG",
        city="Cairo",
        address="secret",
        domain="hidden.eg",
        phone="secret",
    )
    _, one = inputs(row)
    _, two = inputs(dict(row, phone=None, email="secret", description="secret"))
    assert one == two and "secret" not in str(one) and "hidden.eg" not in str(one)


def test_grading():
    assert web("https://WWW.ABC.COM.EG/") == web("abc.com.eg")
    assert industry("shop=travel_agency", "Travel agent") == "canonical"
    assert industry("hotel", "tour operator") == "parent"
    assert industry("shop=wholesale", "food wholesaler") == "compatible_dimension"
    assert description("Makes boxes", "Makes 500 boxes")["category"] == "review_numeric"
    assert description("A", "B")["semantic"] is None
    assert evaluate("phone", "+201001234567", "+201001234568", "EG", ["+201001234568"])["match"] is False
    assert evaluate("phone", "bad", None, "EG")["scorable"] is False
