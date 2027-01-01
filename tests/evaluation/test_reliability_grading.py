"""Offline regression fixtures. No lookup, model, warehouse or benchmark labels required."""

import socket
from unittest.mock import Mock

import pytest

from agents.enricher.evaluation.evidence_grading import (
    domain_decision,
    failure,
    grade_description,
    item,
    stats,
    totals,
)
from agents.enricher.evaluation.scoring import blind_job, score_item
from agents.enricher.integrations import transport
from agents.enricher.integrations.fetcher import (
    FetchedPage,
    extract_structured,
    retry_after,
)
from agents.enricher.integrations.llm import ProviderSession
from agents.enricher.integrations.search import SearchHit, SearchResponse
from agents.enricher.rules.quality import (
    page_kind,
    qualify,
    relationship,
    supported_claims,
)
from agents.enricher.rules.taxonomy import agreement, classify
from agents.enricher.rules.verification import decide
from agents.enricher.workflow.adaptive import AdaptivePipeline
from agents.enricher.workflow.context import CompanyContext
from agents.enricher.workflow.deferred import DeferredStore
from agents.enricher.workflow.extractor import LLMFieldExtractor
from agents.enricher.workflow.planner import next_action
from agents.enricher.workflow.ranking import rank_pages, score_candidate
from benchmarks.reliability.run import validate
from shared.schemas.enrichment_schemas import EnrichmentJob

PHONE = "+201001234567"
GOOD = "https://nilepack.com"
BAD = "https://anothercompany.com"


def job():
    return EnrichmentJob(
        company_id=11,
        company_name="Nile Pack",
        country="EG",
        city="Cairo",
        missing_fields=["phone", "website", "domain", "description"],
        dry_run=True,
    )


def pipeline():
    pipe = AdaptivePipeline(
        search_tool=Mock(),
        fetcher=Mock(),
        social_tool=Mock(),
        extractor=LLMFieldExtractor("", None, "offline"),
        reliability_v2=True,
        max_queries_per_lead=1,
    )
    pipe.search_tool.search.return_value = SearchResponse(query="q", hits=[])

    def fetch(url, **kw):
        name = "Another Company" if url == BAD else "Nile Pack"
        return FetchedPage(
            url=url,
            final_url=url,
            status=200,
            text=f"{name} in Cairo. Phone {PHONE}",
            structured={"company_name": name, "phone": PHONE},
        )

    pipe.fetcher.fetch.side_effect = fetch
    return pipe


@pytest.mark.parametrize(
    ("a", "b", "relation"),
    [
        ("shop=travel_agency", "وكالة سفر", "canonical"),
        ("jewelry_store", "Gems and Jewellery boutique", "canonical"),
        ("retail > jewelry store", "jewelry manufacturing", "different"),
        ("tour operator", "travel agency", "sibling"),
        ("shop=wholesale", "foodstuff wholesale", "more_specific"),
        ("unknown_occupation", "doctor", "unmapped"),
    ],
)
def test_industry(a, b, relation):
    assert agreement(a, b) == relation
    assert classify("unrelated travel agency") is None


@pytest.mark.parametrize("order", [(GOOD, BAD), (BAD, GOOD)])
def test_independent_candidate_states(order):
    c = CompanyContext(job(), v2=True)
    pipe = pipeline()
    for u in order:
        pipe._visit(c, u, False)
    assert c.accepted_site == "nilepack.com"
    assert decide(c)["identity_status"] == "verified"
    assert c.filled["phone"].source_url == GOOD
    assert "anothercompany.com" in c.rejected


def test_competitor_only():
    c = CompanyContext(job(), v2=True)
    pipeline()._visit(c, BAD, False)
    assert not c.filled and decide(c)["identity_status"] == "insufficient_evidence"
    assert (
        score_candidate(c, BAD, "Another Company", "Nile Pack Cairo")["decision"]
        != "eligible"
    )


def test_no_ownership():
    pipe = pipeline()
    pipe.exploratory_limit = 1
    pipe.search_tool.search.return_value = SearchResponse(
        query="q",
        hits=[
            SearchHit("https://genericexample.com", "Nile Pack", "Nile Pack in Cairo")
        ],
    )
    r = pipe.enrich(job())
    d = r.domain_lifecycle[0]
    assert d["discovered"] and d["fetch_success"] and not d["accepted"]
    assert failure(d, "INSUFFICIENT_EVIDENCE", True) == "OWNERSHIP_NOT_VERIFIED"


def test_local_ownership_requires_external_agreement():
    for contact in [None, PHONE]:
        j = job()
        j.company_name = "Nile Pack Solutions International"
        c = CompanyContext(j, v2=True)
        if contact:
            c.observe(
                "https://maps.google.com/listing",
                "Nile Pack Solutions International Cairo " + PHONE,
                "search_snippets",
                scope="SAME_ENTITY",
            )
        pipe = pipeline()
        pipe.fetcher.fetch.side_effect = None
        pipe.fetcher.fetch.return_value = FetchedPage(
            url=GOOD,
            final_url=GOOD,
            status=200,
            text=j.company_name + " Cairo " + PHONE,
            structured={
                "company_name": j.company_name,
                "phone": PHONE,
                "email": "info@nilepack.com",
            },
        )
        pipe._visit(c, GOOD, False)
        assert bool(c.accepted_site) == bool(contact)


def test_review():
    review = dict(
        accepted_domains=["other.com"],
        review_date="2026-01-01",
        reviewer="analyst",
        scope="city",
        independent_source=["https://example.org"],
        reviewer_decision="VERIFIED_ALTERNATIVE",
    )
    assert domain_decision(GOOD, "other.com", review) == "VERIFIED_ALTERNATIVE"
    assert domain_decision(GOOD, "other.com", {}) == "NEEDS_REVIEW"
    assert (
        domain_decision(
            GOOD,
            BAD,
            dict(
                review,
                rejected_domains=["anothercompany.com"],
                reviewer_decision="WRONG_COMPANY",
            ),
        )
        == "WRONG_COMPANY"
    )


@pytest.mark.parametrize(
    ("url", "text", "expected"),
    [
        ("https://nilepack.sa", "Nile Pack Riyadh", "REGIONAL_BRANCH"),
        (GOOD, "Nile Pack parent company", "PARENT_COMPANY"),
        (GOOD, "Nile Pack franchise of a group", "FRANCHISE"),
        (GOOD, "subsidiary of a group", "SUBSIDIARY"),
    ],
)
def test_branch_scope(url, text, expected):
    c = CompanyContext(job(), v2=True)
    scope = relationship(c.job, url, text, named=True)
    assert scope == expected
    c.observe(url, text + " " + PHONE, "structured", scope=scope)
    assert not c.observations and not c.filled


def test_activity_translation():
    pred = "تصميم المجوهرات"
    evidence = [dict(id="E1", supporting_text=pred)]
    assert (
        grade_description("Custom jewelry designs", pred, evidence, True, True)[
            "decision"
        ]
        == "semantic_match"
    )
    assert (
        grade_description("Jewelry store", pred, evidence, True, True)["decision"]
        == "contradiction"
    )
    assert (
        grade_description("Jewellery designs", pred, evidence, True, False)["decision"]
        == "contradiction"
    )


@pytest.mark.parametrize(
    "claim",
    ["Founded in 1979", "Based in Cairo", "Offers surgery", "Owned by a university"],
)
def test_unsupported(claim):
    evidence = [
        dict(id="E1", supporting_text="A medical practice."),
        dict(id="E2", source_type="llm", supporting_text=claim),
    ]
    assert not supported_claims(claim, evidence)[0]["supported"]
    assert not supported_claims(
        "offers surgery",
        [dict(id="E3", supporting_text="Does not offer or offers surgery")],
    )[0]["supported"]


def test_syndication_and_verified_social():
    c = CompanyContext(job(), v2=True)
    for domain in ("one", "two"):
        c.observe(
            "https://" + domain + ".com/list",
            "Nile Pack Cairo sales office " + PHONE,
            "search_snippets",
            scope="SAME_ENTITY",
        )
    assert not c.filled
    c.observe(
        "https://third.com/entry",
        "Cairo Egypt contact for Nile Pack " + PHONE,
        "search_snippets",
        scope="SAME_ENTITY",
    )
    assert (
        c.filled["phone"].value == PHONE and decide(c)["identity_status"] == "probable"
    )
    c.strong_social = True
    c.observe(
        "https://facebook.com/nilepack",
        "Nile Pack Cairo " + PHONE,
        "social",
        scope="SAME_ENTITY",
    )
    assert decide(c)["verified_contact_ids"] and not c.accepted_site


@pytest.mark.parametrize(
    ("code", "status"),
    [(socket.EAI_NONAME, "nxdomain"), (socket.EAI_AGAIN, "temporary_failure")],
)
def test_dns(monkeypatch, code, status):
    monkeypatch.setattr(
        transport, "bounded_lookup", Mock(side_effect=socket.gaierror(code, "lookup"))
    )
    assert transport.preflight(GOOD) == status
    pipe = pipeline()
    pipe.dns_preflight = True
    pipe.max_domains = 1
    r = pipe.enrich(job())
    generated = [t for t in r.action_trace if t["reason"] == "generated domain"]
    assert len(generated) == 1 and generated[0]["cost"]["page_attempts"] == 0
    pipe.fetcher.fetch.assert_not_called()


def test_bad_links_and_priorities():
    meta, values, links = extract_structured(
        '<a href="00971522156691">Call</a><a href="/search">Contact</a><a href="/cart">contact</a>'
        '<a href="/about">About</a><a href="/اتصل-بنا">البريد</a>',
        GOOD,
        "AE",
    )
    assert values["phone"] == "+971522156691" and len(links) == 2
    assert page_kind(links[0]) == "contact"
    c = CompanyContext(job(), v2=True)
    c.accepted_site = "nilepack.com"
    assert rank_pages(c, links, 3) == links[0]
    c.wanted = ["description"]
    assert rank_pages(c, links, 3).endswith("/about")


def test_timeout_resume_without_recrawl(tmp_path):
    pipe = pipeline()
    pipe.deferred = DeferredStore(tmp_path)
    j = job()
    j.known = {"website": GOOD}
    session = pipe.extractor.session
    session.api_key = "offline"

    def fail(*_, **_kwargs):
        session.calls[-1]["error"] = "timeout"
        session.usage["errors"] += 1
        return {}

    session._request = fail
    first = pipe.enrich(j)
    assert (
        first.outcome == "PROVIDER_UNAVAILABLE" and first.filled["phone"].value == PHONE
    )
    assert len(list(tmp_path.glob("*.json"))) == 1
    calls = pipe.fetcher.fetch.call_count
    session._request = lambda *_, **_kwargs: {}
    second = pipe.enrich(j, resume=True)
    assert second.filled == first.filled and calls == pipe.fetcher.fetch.call_count
    assert not pipe.deferred.path(j).exists()
    with pytest.raises(FileNotFoundError):
        pipe.enrich(j, resume=True)


def test_limiter_and_recovery(monkeypatch):
    s = ProviderSession("test", "https://primary.example", "offline")
    s.resume_at = 100
    s._request = Mock(return_value={"ok": True})
    monkeypatch.setattr("time.monotonic", lambda: 80)
    assert not s.request("extract", "q") and not s.calls
    other = ProviderSession("test", "https://secondary.example", "offline")
    other._request = Mock(return_value={"alternative": True})
    s.fallback = other
    assert s.request("extract", "q")["alternative"]
    monkeypatch.setattr("time.monotonic", lambda: 101)
    assert s.request("extract", "q")["ok"] and retry_after("5") == 5


def test_tier_does_not_stop_actions():
    j = job()
    j.known = dict(
        phone=PHONE,
        industry="packaging",
        description="Produces packaging materials in Cairo.",
    )
    c = CompanyContext(j, v2=True)
    assert decide(c)["completeness"] == "gold"
    assert next_action(c, 2, 3, False).kind == "search"


def test_unknown_reference():
    m = stats(
        [
            dict(
                reference=None,
                prediction="x",
                matched=False,
                decision="ADDITIONAL_UNRESOLVED",
            )
        ]
    )
    assert m["unscored"] == 1 and m["precision"] is None and m["recall"] is None


def test_mask_and_replay():
    ref = dict(
        company_id=1,
        company_key="d:nilepack.com",
        company_name="Nile Pack",
        city="Cairo",
        country="EG",
        website=GOOD,
        domain="nilepack.com",
        phone=PHONE,
        email="info@nilepack.com",
        industry="manufacturing",
        description="Manufactures packaging.",
        source_urls=[GOOD],
    )
    j, targets = blind_job(ref, "bronze-hard")
    validate(j)
    assert "nilepack.com" not in j.model_dump_json()
    r = pipeline().enrich(j)
    row = dict(
        input=j.model_dump(),
        result=r.model_dump(),
        score=score_item(ref, targets, "bronze-hard", r).model_dump(),
    )
    a = item(row, ref, {})
    assert a == item(row, ref, {})
    assert totals([a])["logical_fields"]["references"] == 5


def test_building_qualification():
    j = job()
    j.company_name = "Pearl Tower"
    c = CompanyContext(j, v2=True, max_domains=2)
    c.queries.append("Pearl Tower Cairo")
    assert qualify(j.company_name)["entity_type"] == "building"
    assert next_action(c, 4, 3, False).reason != "generated domain"


def test_identity_hidden_in_display_name():
    ref = dict(
        company_id=7,
        company_name="Nile Pack - NilePack.com",
        city="Cairo",
        country="EG",
        domain="nilepack.com",
        phone=PHONE,
    )
    masked, _ = blind_job(ref, "bronze-hard")
    validate(masked)
    assert (
        masked.company_name == "Nile Pack"
        and "nilepack.com" not in masked.model_dump_json().casefold()
    )
    assert ref["company_name"].endswith(".com")
