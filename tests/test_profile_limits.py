"""The limits on client input (shared/input_guardrails.py, output_schemas.py) must not break a normal search."""

from shared.input_guardrails import clean_text
from shared.schemas.input_schemas import CompanyInput
from shared.schemas.output_schemas import CompanyProfile, CompanyProfileDraft

BASE = {"company_name": "Nile Plastics", "primary_domain": "Plastics", "business_model": "manufacturer", "confidence": 0.9}


def test_an_llm_that_writes_too_much_does_not_fail_the_search():
    offering = {"name": "n" * 500, "kind": "product", "description": "d" * 5000, "category": "c" * 300, "price": "extra key",
                "evidence": [{"source_url": "https://a.co", "snippet": "s" * 5000, "page": 3}] * 30}
    draft = CompanyProfileDraft.model_validate({**BASE, "offerings": [offering] * 60})
    profile = CompanyProfile(**{**BASE, "offerings": draft.offerings, "target_buyer_segments": ["b" * 400] * 90,
                                "gaps": ["g" * 900] * 50})
    assert len(profile.offerings) == 40 and len(profile.offerings[0].name) == 200
    assert len(profile.target_buyer_segments) == 60 and len(profile.target_buyer_segments[0]) == 200
    assert len(profile.gaps[0]) == 500


def test_a_client_text_keeps_its_lines():
    text = "اسم الشركة: النيل\r\nCompany name:\tNile\u200b Co\n\nWe make cartons"
    assert CompanyInput(company_description=text).company_description == "اسم الشركة: النيل\nCompany name: Nile Co\n\nWe make cartons"


def test_a_name_stays_on_one_line():
    assert clean_text("Nile\nCo") == "Nile Co"
