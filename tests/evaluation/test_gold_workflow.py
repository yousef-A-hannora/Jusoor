"""Offline masked Gold smoke tests and report checks."""

import json
import sqlite3
from contextlib import closing
from unittest.mock import Mock

import pytest

from agents.enricher.evaluation import smoke
from agents.enricher.evaluation.gold.report import classify, estimate, summarize
from agents.enricher.integrations.fetcher import FetchedPage
from agents.enricher.integrations.search import SearchHit, SearchResponse
from agents.enricher.integrations.social import SocialLookupResult
from agents.enricher.workflow.adaptive import AdaptivePipeline
from agents.enricher.workflow.extractor import LLMFieldExtractor
from shared.schemas.enrichment_schemas import EnrichmentResult, FieldEvidence


def examples():
    rows = []
    for i, name in enumerate(("Nile Pack", "Delta Cartons", "Cairo Boxes"), 1):
        domain = name.lower().replace(" ", "") + ".example"
        rows.append(dict(
            company_id=i, company_name=name, country="EG", city="Cairo",
            company_key=f"d:{domain}", source_urls=[f"https://{domain}/about"],
            website=f"https://{domain}", domain=domain, address=f"See {domain}",
            industry="packaging", description=f"{name} makes packaging for shops in Egypt.",
            phone=f"+20100123456{i}", email=f"sales@{domain}",
        ))
    return rows


@pytest.mark.parametrize("available", [True, False])
def test_three_masked_companies(tmp_path, monkeypatch, available):
    rows = examples()
    snapshot = tmp_path / "gold.json"
    snapshot.write_text(json.dumps(rows), encoding="utf-8")
    search, fetcher, social, writer = Mock(), Mock(), Mock(), Mock()
    social.lookup.return_value = SocialLookupResult(skipped_reason="disabled"), []

    def discover(query):
        if not available:
            return SearchResponse(query=query, unavailable=True)
        row = next(row for row in rows if row["company_name"] in query)
        return SearchResponse(query=query, hits=[SearchHit(row["website"], row["company_name"], "Cairo")])

    def fetch(url, **kwargs):
        row = next(row for row in rows if row["website"] == url)
        return FetchedPage(url=url, final_url=url, status=200, text=row["company_name"] + " in Cairo",
                           structured={k: row[k] for k in ("company_name", "phone", "email", "description")})

    search.search.side_effect = discover
    fetcher.fetch.side_effect = fetch
    pipeline = AdaptivePipeline(search_tool=search, fetcher=fetcher, social_tool=social, writer=writer,
                                extractor=LLMFieldExtractor("", None, "test"))
    factory = Mock(return_value=pipeline)
    monkeypatch.setattr(smoke, "build_pipeline", factory)
    assert smoke.run_smoke(snapshot, tmp_path) is available
    factory.assert_called_once_with(dry_run=True)
    writer.write.assert_not_called()
    results = json.loads(next(tmp_path.glob("*/results.json")).read_text(encoding="utf-8"))
    assert len(results) == 3
    for case, row in zip(results, rows):
        job = case["input"]
        assert job["tier"] == "bronze" and job["dry_run"]
        assert not job["company_key"] and not job["source_urls"]
        assert set(job["known"]) == {"company_name", "country", "city"}
        assert row["domain"] not in json.dumps(job)
        assert case["result"]["action_trace"][0]["action"] == "search"
        assert case["outcome"] == ("match" if available else "search unavailable")


def test_insufficient_distinct_gold_sites():
    rows = examples()
    rows[0]["website"] = None
    with pytest.raises(ValueError, match="three distinct"):
        smoke.select_cases(rows + rows)


def test_replay_uses_recorded_pages_without_live_factory(tmp_path, monkeypatch):
    rows = examples()
    snapshot = tmp_path / "gold.json"
    snapshot.write_text(json.dumps(rows), encoding="utf-8")
    with closing(sqlite3.connect(tmp_path / "query_cache.sqlite")) as db:
        db.execute("CREATE TABLE query_cache(query TEXT, results_json TEXT, fetched_at REAL)")
        for row in rows:
            name, url = row["company_name"], row["website"]
            hits = [{"url": url, "title": name, "snippet": "Cairo"}]
            db.execute("INSERT INTO query_cache VALUES (?, ?, 1)", (f"{name} Cairo Egypt", json.dumps(hits)))
            pages = [{"url": url, "final_url": url, "status": 200, "text": f"{name} in Cairo"}]
            (tmp_path / f"{row['company_id']}.evidence.json").write_text(json.dumps(pages), encoding="utf-8")
        db.commit()
    monkeypatch.setattr(smoke, "build_pipeline", Mock(side_effect=AssertionError("Live factory called")))
    assert smoke.run_smoke(snapshot, tmp_path, replay=tmp_path)


def sample(tier="gold", phone="+201001234567", description=True):
    rec = dict(company_id=1, country="EG", company_name="Nile", phone="+201001234567",
               industry="Cartons", description="Manufactures cartons in Egypt")
    values = dict(phone=phone, industry="Packaging")
    if tier == "gold":
        values["description"] = rec["description"]
    result = EnrichmentResult(
        company_id=1, new_level=tier, previous_level="bronze",
        filled={k: FieldEvidence(value=v, source_url="https://example.org") for k, v in values.items()},
    )
    row = classify(rec, result, {"industry": True, "description": description})
    return dict(row, usage={"prompt_tokens": 100}, grading={"completion_tokens": 25})


def test_verification_requires_tier_specific_evidence():
    assert sample()["verified"]
    assert not sample(phone="+201009876543")["verified"]
    assert not sample(description=False)["verified"]
    assert sample(tier="silver", description=False)["verified"]
    assert not sample(description="true")["verified"]
    assert sample(description=[True])["verified"]
    assert not sample(description=[False])["verified"]
    assert not sample(description=[True, False])["verified"]


def test_cost_includes_unsuccessful_and_ineligible_attempts():
    summary = summarize([sample(), sample(description=False), dict(sample(), eligible=False)])
    assert (summary["eligible"], summary["promoted"], summary["verified"]) == (2, 2, 1)
    assert summary["total_per_verified_egp"] == pytest.approx((300*2.90 + 75*17.40)/1e6)
    assert summary["fields"]["description"]["precision"] == 0.5
    assert summarize([sample(description=False)])["enrichment_per_verified_egp"] is None
    assert estimate({"prompt_tokens": 1000000, "cached_prompt_tokens": 1000000}) == pytest.approx(0.14)
