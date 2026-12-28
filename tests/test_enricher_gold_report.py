"""Masked Gold audit checks, no live services."""
import pytest

from agents.enricher.evaluation.gold_report import classify, estimate, summarize
from shared.schemas.enrichment_schemas import EnrichmentResult, FieldEvidence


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
