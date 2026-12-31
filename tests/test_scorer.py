"""Deterministic offline & live PostgreSQL/SearXNG checks for Agent 5 (Need Scorer).

Run offline:
    python -m tests.test_scorer
Run with live Postgres + SearXNG:
    python -m tests.test_scorer --live
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import sys
import tempfile
import types
from datetime import date
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

load_dotenv(ROOT / ".env")
os.environ["OPENROUTER_API_KEY"] = ""          # repeatable and free: LLM answers are stand-ins

from agents.scorer import (  # noqa: E402
    EvidenceRecord,
    EvidenceRegistry,
    FeedbackStore,
    GoldenCreditPolicy,
    InMemorySignalProvider,
    LeadOutcome,
    LiveSignalSearcher,
    NeedScorerAgent,
    PostgresFeedbackStore,
    PostgresSignalProvider,
    ScorerLeadInput,
    WeightCalibrator,
    WeightProfile,
    XAIEngine,
    compute_evidence_precision,
    evaluate_ranking,
    is_placeholder_url,
    recency_decay,
    render_html_report,
    render_markdown_report,
    sample_evidence_audit,
    sanitize_contact,
    summarize_efficiency,
    validate_urls_async,
)
from agents.scorer.xai_engine import NegativeFlagAssessment, ProductFitAssessment  # noqa: E402
from shared.schemas.lead_schemas import MatchedLead  # noqa: E402
from shared.schemas.output_schemas import CompanyProfile, Evidence, Offering  # noqa: E402

FAIL: list[str] = []
REF_DATE = date(2026, 12, 21)
LIVE = "--live" in sys.argv


def check(cond: bool, msg: str) -> None:
    print(("ok   " if cond else "FAIL ") + msg)
    if not cond:
        FAIL.append(msg)


def run(coro):
    return asyncio.run(coro)


def load_natpack_profile() -> CompanyProfile:
    raw = json.loads((ROOT / "agents" / "profiler" / "samples" / "netpack_profile.json").read_text(encoding="utf-8"))
    return CompanyProfile.model_validate(raw)


def main() -> None:
    natpack = load_natpack_profile()

    # 1. Input adapters & defensive coercion (Agent 3, Agent 4, identifier sample)
    print("\n-- 1. input adapters & defensive coercion")
    m_lead = MatchedLead(
        id="d:domty.org|EG",
        company_name="Domty",
        tier="golden",
        category="Food & Beverage",
        subcategories=["juice", "milk"],
        country="EG",
        location="6th of October City",
        description="Manufactures packaged dairy, milk, and juice products in bottles across Egypt.",
        email="info@domty.org",
        phone="+20202016484",
        website="https://domty.org",
        domain="domty.org",
        company_size="501-1000",
        source_urls=["https://domty.org/about"],
        explanation="Food manufacturer.",
        fields_for_agent3=[],
    )
    adapted_a3 = ScorerLeadInput.from_matched_lead(m_lead)
    check(adapted_a3.company_id == "d:domty.org|EG" and adapted_a3.products == ["juice", "milk"],
          "Agent 3 MatchedLead adapts cleanly")

    a4_payload = {
        "company_key": "d:pharma-x.com|EG",
        "rank": 1,
        "status": "enriched",
        "identity_confidence": 0.92,
        "country": "Egypt",
        "company_name": "Pharma X",
        "filled": {
            "website": {"value": "https://pharma-x.com", "source_url": "https://pharma-x.com/", "confidence": None},
            "description": {
                "value": "Pharmaceutical manufacturer producing syrups, suspensions, and liquid medicines in 100ml bottles.",
                "source_urls": ["https://pharma-x.com/about"],
                "confidence": None,
            },
            "industry": {"value": "Pharmaceuticals", "source_url": "https://pharma-x.com/about", "confidence": 0.9},
            "email": {"value": "export.sales@pharma-x.com", "source_url": "https://pharma-x.com/contact", "confidence": 0.88},
            "phone": {"value": "01001234567", "source_url": "https://pharma-x.com/contact", "confidence": 0.88},
        },
        "extra": {
            "products": "syrups; suspensions, drops",
            "size_range": "201-500",
            "export_countries": ["SA", "AE", "KW"],
            "certifications": ["GMP", "ISO 9001"],
        },
        "pages_read": ["https://pharma-x.com/", "https://pharma-x.com/about", "https://pharma-x.com/contact"],
    }
    adapted_a4 = ScorerLeadInput.from_enriched_lead(a4_payload)
    check(
        adapted_a4.identity_confidence == 0.92
        and adapted_a4.products == ["syrups", "suspensions", "drops"]
        and {e.trust_weight for e in adapted_a4.evidence} == {0.9, 0.85},
        "Agent 4 enriched JSON handles null confidence & delimited product strings",
    )

    sample_json = json.loads((ROOT / "agents" / "identifier" / "samples" / "output_example.json").read_text(encoding="utf-8"))
    adapted_sample = ScorerLeadInput.from_identifier_sample(sample_json["leads"][0])
    check(adapted_sample.company_id == "d:acdima-egypt.com|EG" and adapted_sample.tier == "silver",
          "Identifier output_example.json sample adapts cleanly")

    try:
        WeightProfile(hot_threshold=40, warm_threshold=50)
        bad_wp_accepted = True
    except Exception:
        bad_wp_accepted = False
    check(not bad_wp_accepted, "WeightProfile rejects hot_threshold <= warm_threshold")

    # 2. Eligibility gate, client self-exclusion & duplicate deduplication
    print("\n-- 2. eligibility gate, self-exclusion & deduplication")
    gate_leads = [
        a4_payload,
        dict(a4_payload),  # exact duplicate company_key
        {"company_id": "dup-dom", "company_name": "Pharma X Branch", "country": "EG", "website": "https://www.pharma-x.com", "description": "Duplicate domain in Egypt."},
        {"company_id": "self-name", "company_name": "Natpack", "country": "EG", "description": "Plastic packaging solutions."},
        {"company_id": "self-dom", "company_name": "Natpack Factory", "country": "EG", "website": "https://natpack.info/en/", "description": "Plastic bottles."},
        {"company_id": "amb-1", "company_name": "Al Salam Trading", "status": "ambiguous", "country": "EG", "description": "Generic trading company."},
        {"company_id": "nf-1", "company_name": "Ghost Co", "status": "not_found", "country": "EG", "description": "Unknown."},
        {"company_id": "low-id", "company_name": "Maybe Co", "status": "partial", "identity_confidence": 0.3, "country": "EG", "description": "Makes cosmetics."},
        {"company_id": "empty-1", "company_name": "No Desc Co", "status": "raw", "country": "EG"},
    ]
    agent = NeedScorerAgent(api_key="", reference_date=REF_DATE)
    resp = run(agent.score(natpack, gate_leads, use_llm=False))
    check(len(resp.leads) == 1 and resp.leads[0].company_name == "Pharma X", "only unique eligible non-self lead is scored")
    skip_reasons = [s.reason for s in resp.skipped_leads]
    check(
        skip_reasons.count("duplicate_lead") == 2
        and skip_reasons.count("client_self_match") == 2
        and "ambiguous_identity" in skip_reasons
        and "not_found" in skip_reasons,
        f"duplicates and self-matches cleanly skipped ({skip_reasons})",
    )

    # 3. XAI mathematical invariants (cap-exact per-signal attribution, Shapley exactness, monotonicity)
    print("\n-- 3. XAI math invariants, cap saturation & monotonicity")
    competitor_lead = {
        "company_key": "d:rival-pack.com|EG",
        "company_name": "Rival Pack Egypt",
        "country": "EG",
        "industry": "Plastic packaging manufacturer",
        "description": "Plastic packaging manufacturer with blow molding and extrusion lines making bottles and tubes.",
        "products": ["plastic bottles", "tubes"],
        "phone": "+20225551111",
        "email": "sales@rival-pack.com",
        "website": "https://rival-pack.com",
        "company_size": "201-500",
        "source_urls": ["https://rival-pack.com/about"],
        "status": "enriched",
        "identity_confidence": 0.9,
    }
    fresh_sig = EvidenceRecord(
        evidence_id="sig_fresh",
        signal_type="expansion",
        claim="Announced a second production line for liquid syrups in October 2026",
        source_url="https://news.example.com/pharma-x-expansion",
        snippet="New liquid line opening Q1 2027",
        observed_date="2026-10-15",
        source_name="postgres_fact_signal",
    )
    tender_sig = EvidenceRecord(
        evidence_id="sig_tender",
        signal_type="tender",
        claim="Issued RFQ tender for 5M pharmaceutical HDPE bottles",
        source_url="https://tenders.example.com/pharma-x-rfq",
        snippet="Tender closing Dec 2026",
        observed_date="2026-12-05",
        source_name="postgres_fact_signal",
    )
    hiring_sig = EvidenceRecord(
        evidence_id="sig_hire",
        signal_type="hiring",
        claim="Hiring a packaging development engineer",
        source_url="https://jobs.example.com/pharma-x-eng",
        snippet="Seeking packaging engineer in Cairo",
        observed_date="2026-12-01",
        source_name="postgres_fact_signal",
    )
    old_sig = EvidenceRecord(
        evidence_id="sig_old",
        signal_type="expansion",
        claim="Opened a warehouse in 2024",
        source_url="https://news.example.com/domty-2024",
        snippet="Warehouse opened",
        observed_date="2024-06-01",
        source_name="postgres_fact_signal",
    )
    # Also test automatic source hydration for a lead with empty source_urls
    sourceless_lead = {
        "company_key": "d:hydrated-cosmetics.eg|EG",
        "company_name": "Hydrated Cosmetics",
        "country": "EG",
        "industry": "Cosmetics",
        "description": "Manufactures skincare creams, lotions, and shampoos in tubes and bottles.",
        "products": ["shampoo", "lotion", "cream"],
        "phone": "N/A",  # invalid placeholder phone -> must get 0 phone points
        "email": "customer.service@hydrated-cosmetics.eg",  # dotted role email -> must be kept!
        "source_urls": [],
        "status": "raw",
    }
    sig_provider = InMemorySignalProvider(
        signals_by_key={
            "d:pharma-x.com|EG": [fresh_sig, tender_sig, hiring_sig],  # raw > 39 pts -> saturates 30.0 cap!
            "d:domty.org|EG": [old_sig],
        },
        sources_by_key={
            "d:hydrated-cosmetics.eg|EG": ["https://directory.example.eg/hydrated-cosmetics"],
        },
    )
    scored_agent = NeedScorerAgent(api_key="", signal_provider=sig_provider, reference_date=REF_DATE)
    ranked = run(scored_agent.score(natpack, [m_lead, a4_payload, competitor_lead, sourceless_lead], use_llm=False))
    check(len(ranked.leads) == 4, "all 4 eligible leads scored")
    by_name = {l.company_name: l for l in ranked.leads}
    pharma_scored = by_name["Pharma X"]
    domty_scored = by_name["Domty"]
    hydrated_scored = by_name["Hydrated Cosmetics"]
    rival_scored = by_name["Rival Pack Egypt"]

    check(
        pharma_scored.rank == 1 and rival_scored.rank == 4,
        "saturated fresh-signal buyer ranks #1 and competitor ranks last",
    )
    check(
        pharma_scored.breakdown.timing == 30.0
        and any(c.feature == "timing.expansion" for c in pharma_scored.xai.feature_contributions)
        and any(c.feature == "timing.tender" for c in pharma_scored.xai.feature_contributions),
        "atomic per-signal timing contributions scale proportionally to exact 30.0 cap",
    )
    all_dual_invariants = all(
        math.isclose(
            sum(c.shap_delta for c in l.xai.feature_contributions),
            l.xai.raw_score - l.xai.base_score,
            abs_tol=1e-2,
        )
        and math.isclose(
            l.breakdown.product_fit
            + l.breakdown.timing
            + l.breakdown.size
            + l.breakdown.reachability
            + l.breakdown.confidence
            + l.breakdown.negative,
            l.xai.raw_score,
            abs_tol=0.05,
        )
        for l in ranked.leads
    )
    check(all_dual_invariants, "both dimension-cap additivity and Shapley local accuracy hold under saturation")
    check(
        hydrated_scored.reasons and hydrated_scored.reasons[0].source_url == "https://directory.example.eg/hydrated-cosmetics",
        "lead with empty source_urls hydrated automatically from SignalProvider.fetch_company_sources",
    )
    check(
        hydrated_scored.contact.phone is None
        and hydrated_scored.contact.email == "customer.service@hydrated-cosmetics.eg"
        and hydrated_scored.breakdown.reachability == 4.0,
        "placeholder 'N/A' phone rejected (0 pts) while dotted role email 'customer.service@' kept (+4 pts)",
    )
    check(
        pharma_scored.contact.phone == "+201001234567" and pharma_scored.contact.email == "export.sales@pharma-x.com",
        "Egyptian national phone normalized to E.164 (+20...) and 'export.sales@' kept",
    )

    # 4. Faithfulness Gate, evidence_id deduplication & PII filter
    print("\n-- 4. faithfulness gate, evidence_id dedup & PII sanitization")
    reg = EvidenceRegistry(reference_date=REF_DATE)
    good_ev = reg.register(
        signal_type="expansion",
        claim="Expanded plant capacity; contact person.name@company.com or +201001234567",
        source_url="https://verified.example.com/news",
        observed_date="2026-11-01",
    )
    assert good_ev is not None
    engine = XAIEngine()
    fake_fit = ProductFitAssessment(
        direct_offering_match=0.8,
        segment_alignment=0.8,
        negative=NegativeFlagAssessment(is_competitor=True, is_in_house=True),  # -70 raw -> capped at -40
        candidate_reasons=[
            {"text": "Clean LLM summary of plant expansion", "evidence_id": good_ev.evidence_id, "source_url": good_ev.source_url, "category": "expansion"},
            {"text": "Duplicate raw fallback for same evidence_id", "evidence_id": good_ev.evidence_id, "source_url": good_ev.source_url, "category": "expansion"},
            {"text": "Hallucinated unsourced reason", "evidence_id": None, "source_url": "", "category": "timing"},
            {"text": "Hallucinated evil URL", "evidence_id": None, "source_url": "https://unverified-fake.example.com/x", "category": "news"},
            {"text": "Missing ev id", "evidence_id": "ev_does_not_exist", "source_url": "https://verified.example.com/news", "category": "news"},
        ],
    )
    bd_cap, xai_check, kept_reasons = engine.evaluate(
        lead=adapted_a4,
        rubric=scored_agent.rubric_builder.build_offline(natpack),
        registry=reg,
        fit=fake_fit,
        has_valid_phone=True,
        has_valid_email=True,
        has_valid_website=True,
    )
    check(
        len(kept_reasons) == 1
        and kept_reasons[0].text == "Clean LLM summary of plant expansion"
        and xai_check.dropped_unverified_claims == 3,
        "Faithfulness Gate drops 3 hallucinated claims and deduplicates same evidence_id",
    )
    check(
        bd_cap.negative == -40.0
        and math.isclose(
            sum(c.points for c in xai_check.feature_contributions if c.dimension == "negative"),
            -40.0,
            abs_tol=1e-3,
        ),
        "multiple negative flags (-70 raw) scale proportionally to exact -40.0 cap",
    )
    from agents.scorer.evidence import scrub_pii_text as _scrub
    check(
        "2026 (2026-10-15)" in _scrub("Announced in October 2026 (2026-10-15)")
        and "Q135478610" in _scrub("Verified entity on Wikidata (Q135478610)")
        and "[redacted-phone]" in _scrub("Call +201001234567 today")
        and "[redacted-email]" in _scrub("Email leak@co.com today"),
        "PII scrubber preserves dates like '2026 (2026-10-15)' while redacting real emails & phones",
    )
    check("[redacted-email]" in good_ev.claim and "[redacted-phone]" in good_ev.claim,
          "PII scrubber removes raw emails and phones from evidence text")
    check(
        sanitize_contact(email="owner@gmail.com").email is None
        and sanitize_contact(email="john.smith@acme.com").email is None
        and sanitize_contact(email="ahmed_hassan@acme.com").email is None
        and sanitize_contact(email="sara.ali92@acme.com").email is None
        and sanitize_contact(email="tech-support@acme.com").email == "tech-support@acme.com"
        and sanitize_contact(phone="12345", country="EG").phone is None
        and sanitize_contact(phone="000000000", country="EG").phone is None,
        "strict email & phone validation filters personal/invalid contacts and keeps hyphenated role emails",
    )

    # 5. Recency decay, Counterfactual feasibility & Multi-sector competitor logic
    print("\n-- 5. recency decay, feasible counterfactuals & multi-sector rubric")
    d_fresh = recency_decay("2026-12-01", reference_date=REF_DATE)
    d_year = recency_decay("2025-12-21", reference_date=REF_DATE)
    d_old = recency_decay("2024-06-01", reference_date=REF_DATE)
    check(d_fresh > d_year > d_old and abs(d_year - 0.5) < 0.03,
          f"exponential recency decay verified (fresh={d_fresh}, 12m={d_year}, 30m={d_old})")
    check(
        rival_scored.xai.counterfactuals
        and "Disqualifying negative flag" in rival_scored.xai.counterfactuals[0].actionable_changes[0],
        "competitor lead gets disqualifier explanation instead of misleading enrichment advice",
    )
    check(
        domty_scored.xai.counterfactuals
        and any(cf.target_band == "hot" for cf in domty_scored.xai.counterfactuals),
        "Domty receives actionable counterfactual to reach HOT",
    )

    # Test Software sector profile (universal competitor detection beyond packaging)
    sw_profile = CompanyProfile(
        company_name="Nile Code",
        country="Egypt",
        languages=["English"],
        primary_domain="Custom software & ERP",
        secondary_domains=["IT outsourcing"],
        business_model="software",
        offerings=[
            Offering(
                name="Hospital & Retail ERP",
                kind="service",
                description="Cloud ERP and mobile apps for hospitals, retail chains, and logistics companies.",
                category="Software",
                evidence=[Evidence(source_url="https://nilecode.example.eg", snippet="Cloud ERP")],
            )
        ],
        target_buyer_segments=["Hospitals", "Retail chains", "Logistics companies"],
        geography_served=["Egypt", "Saudi Arabia"],
        size_signals=["100+ engineers"],
        confidence=0.9,
    )
    sw_leads = [
        {
            "company_key": "d:delta-hospitals.eg|EG",
            "company_name": "Delta Hospitals Group",
            "country": "EG",
            "industry": "Hospitals & Healthcare",
            "description": "Private hospital group operating 8 branches and outpatient healthcare centers across Cairo.",
            "website": "https://delta-hospitals.eg",
            "email": "info@delta-hospitals.eg",
            "phone": "+20227778888",
            "source_urls": ["https://delta-hospitals.eg/about"],
            "status": "enriched",
        },
        {
            "company_key": "d:cairo-dev-shop.eg|EG",
            "company_name": "Cairo Dev House",
            "country": "EG",
            "industry": "Custom software & ERP",
            "description": "Software house providing custom software development company services and IT outsourcing.",
            "website": "https://cairo-dev-shop.eg",
            "email": "hello@cairo-dev-shop.eg",
            "phone": "+20227779999",
            "source_urls": ["https://cairo-dev-shop.eg/about"],
            "status": "enriched",
        },
    ]
    sw_resp = run(scored_agent.score(sw_profile, sw_leads, use_llm=False))
    check(
        sw_resp.leads[0].company_name == "Delta Hospitals Group"
        and sw_resp.leads[1].company_name == "Cairo Dev House"
        and sw_resp.leads[1].breakdown.negative <= -30.0,
        "universal profile-driven rubric & competitor detection works on Software sector",
    )

    # 6. Arabic output & Markdown XAI report
    print("\n-- 6. Arabic output & Markdown report")
    ar_profile = CompanyProfile(
        company_name="النيل للعبوات البلاستيكية",
        country="Egypt",
        languages=["Arabic"],
        primary_domain="Plastic packaging",
        business_model="manufacturer",
        offerings=[
            Offering(
                name="عبوات وزجاجات بلاستيك",
                kind="product",
                description="تصنيع عبوات بلاستيك وزجاجات للأدوية ومستحضرات التجميل والأغذية",
                category="Packaging",
                evidence=[Evidence(source_url="https://nilepack.example.com", snippet="عبوات بلاستيك")],
            )
        ],
        target_buyer_segments=["مصانع الأدوية", "مصانع مستحضرات التجميل"],
        geography_served=["Egypt", "Saudi Arabia"],
        size_signals=["500+ employees", "ISO 7"],
        confidence=0.9,
    )
    ar_lead = {
        "company_key": "d:cairo-pharma.eg|EG",
        "company_name": "القاهرة للأدوية",
        "country": "مصر",
        "industry": "صناعة الأدوية",
        "description": "تصنيع مستحضرات دوائية وشراب وقطرات في عبوات وزجاجات للسوق المصري والخليجي.",
        "products": ["شراب", "قطرات", "ادوية"],
        "phone": "0223334444",
        "email": "info@cairo-pharma.eg",
        "website": "https://cairo-pharma.eg",
        "source_urls": ["https://cairo-pharma.eg/about"],
        "status": "enriched",
        "identity_confidence": 0.9,
    }
    ar_resp = run(scored_agent.score(ar_profile, [ar_lead], use_llm=False))
    check(
        ar_resp.run.output_language == "ar"
        and "لا توجد" in ar_resp.leads[0].why_now
        and ar_resp.leads[0].contact.phone == "+20223334444",
        "Arabic profile produces Arabic explanations and normalizes phone with country='مصر'",
    )
    md = render_markdown_report(ranked)
    check("# Need Scorer Report — Natpack" in md and "Glass-Box XAI Attribution" in md and "timing.expansion" in md,
          "Markdown XAI report renders per-signal waterfall table, citations, and counterfactuals")

    # 7. Async LiveSignalSearcher, full country name matching & pre-screen shortlisting
    print("\n-- 7. async SearXNG live search & pre-screen shortlisting")
    searched_queries: list[str] = []

    def mock_fetch(query: str):
        searched_queries.append(query)
        return [
            {
                "title": "Pharma X announces new production line in Cairo",
                "content": "Expansion of liquid manufacturing capacity in Egypt, 2026-11-10.",
                "url": "https://biznews.example.com/pharma-x-line",
                "publishedDate": "2026-11-10",
            },
            {
                "title": "Unrelated company in Brazil announces expansion",
                "content": "New factory in Sao Paulo.",
                "url": "https://brazil.example.com/other",
            },
            {
                "title": "Pharma X social post",
                "content": "Hiring now",
                "url": "https://www.facebook.com/pharmax",
            },
        ]

    # Note: adapted_a4 has country="Egypt" (full country name!) and domain="pharma-x.com" (not biznews.example.com)
    from shared import llm as _llm
    from agents.scorer.live_search import matches_company, search_company_signals
    from agents.scorer.signals import map_signal_type
    from agents.scorer.service import scorer_input as _svc_scorer_input

    _orig_llm_avail, _orig_ask_json = _llm.available, _llm.ask_json

    async def _mock_confirm_first(system, data, model=None, max_tokens=900, *, prompt_name=None):
        out = []
        for r in data["results"]:
            if "Pharma X announces new production line" in r["title"]:
                out.append({
                    "id": r["id"],
                    "same_company": True, "confidence": 0.9,
                    "is_event": True,
                    "type": "expansion",
                    "date": "2026-11-10",
                    "quote": "Pharma X announces new production line in Cairo",
                })
        return {"results": out}

    _llm.available = lambda: True
    _llm.ask_json = _mock_confirm_first
    try:
        searcher = LiveSignalSearcher(
            fetcher=mock_fetch, min_interval_seconds=0.0, max_queries_per_lead=2, reference_date=REF_DATE
        )
        hits_async = run(searcher.search_lead_async(adapted_a4))
        first_calls = len(searched_queries)
        hits_cached = run(searcher.search_lead_async(adapted_a4))
        check(
            len(hits_async) == 1 and hits_async[0].signal_type == "expansion" and hits_async[0].observed_date == "2026-11-10",
            "async LiveSignalSearcher matches full country name 'Egypt' via two-key verification + LLM confirm",
        )
        check(len(searched_queries) == first_calls and len(hits_cached) == 1, "async LiveSignalSearcher caches repeated queries")

        # Verify enable_live_search skips competitors via pre-screening
        searched_queries.clear()
        shortlist_searcher = LiveSignalSearcher(
            fetcher=mock_fetch, min_interval_seconds=0.0, max_queries_per_lead=1, reference_date=REF_DATE
        )
        ls_agent = NeedScorerAgent(api_key="", live_searcher=shortlist_searcher, live_search_top_k=5, reference_date=REF_DATE)
        _ = run(ls_agent.score(natpack, [a4_payload, competitor_lead], use_llm=False, enable_live_search=True))
        check(
            len(searched_queries) == 1 and "Pharma X" in searched_queries[0] and "Rival Pack" not in searched_queries[0],
            "enable_live_search pre-screens out competitors before querying SearXNG",
        )

        # 7b. Buying-signal updates 1-3: table rows, Palm Egypt, undated/2014 decay, bad LLM/quote, SearXNG down
        print("\n-- 7b. signal quality gates (updates 1-3)")
        check(
            map_signal_type("", "opens a new factory") == "expansion"
            and map_signal_type("", "wins tender") == "tender"
            and map_signal_type("", "engineering services") == "news"
            and map_signal_type("", "production capacity of 500 tons") == "news"
            and map_signal_type("", "smoking is forbidden") == "news"
            and map_signal_type("", "trade and investment company") == "news",
            "whole-word map_signal_type passes all 6 update-3 table rows",
        )

        table_cases = [
            ("opens a new factory", "expansion"),
            ("wins tender", "tender"),
            ("engineering services", None),
            ("production capacity of 500 tons", None),
            ("smoking is forbidden", None),
            ("trade and investment company", None),
        ]
        case_lead = ScorerLeadInput(
            company_id="c_acme", company_name="Acme Packaging", country="EG", city="Cairo", domain="acmepack.eg"
        )
        for phrase, expected_type in table_cases:
            def _fetch_case(q, _p=phrase):
                return [{
                    "title": f"Acme Packaging {_p} in Cairo",
                    "content": f"Report: Acme Packaging {_p} in Egypt.",
                    "url": "https://news.example.com/case",
                    "publishedDate": "2026-11-01",
                }]

            async def _llm_case(system, data, model=None, max_tokens=900, *, prompt_name=None, _exp=expected_type, _p=phrase):
                if _exp is None:
                    return {"results": [{"id": r["id"], "same_company": True, "confidence": 0.9, "is_event": False, "type": None, "date": None, "quote": ""} for r in data["results"]]}
                return {"results": [{"id": r["id"], "same_company": True, "confidence": 0.9, "is_event": True, "type": _exp, "date": "2026-11-01", "quote": _p} for r in data["results"]]}

            _llm.ask_json = _llm_case
            got, ok = run(search_company_signals(case_lead, fetcher=_fetch_case, max_queries=1, reference_date=REF_DATE))
            if expected_type is None:
                check(ok and got == [], f"table row '{phrase}' -> not a signal")
            else:
                check(ok and len(got) == 1 and got[0].signal_type == expected_type, f"table row '{phrase}' -> {expected_type}")

        # Palm Egypt false positive vs true positive vs own domain
        palm_lead = ScorerLeadInput(
            company_id="c_palm", company_name="Palm Egypt", country="EG", city="Cairo", domain="palmegypt.com"
        )
        check(
            not matches_company(palm_lead, {"title": "New palm oil factory to open in Egypt", "content": "Industry news.", "url": "https://news.example.com/palm-oil"}),
            "Palm Egypt rejects 'New palm oil factory to open in Egypt'",
        )
        check(
            matches_company(palm_lead, {"title": "Palm Egypt opens a new factory in Cairo", "content": "Expansion announced.", "url": "https://news.example.com/palm-egypt"}),
            "Palm Egypt accepts 'Palm Egypt opens a new factory in Cairo'",
        )
        check(
            matches_company(palm_lead, {"title": "Press release", "content": "New line.", "url": "https://www.palmegypt.com/news/1"}),
            "Palm Egypt accepts its own official domain",
        )

        # Undated signal does not get full points; 2014 signal gives 0 timing points and no false why_now
        from datetime import datetime, timezone
        svc_in = _svc_scorer_input(
            {
                "company_id": 99, "company_name": "Delta Pack", "country": "EG", "city": "Cairo",
                "industry": "Food & Beverage", "description": "Manufactures juice and milk bottles in Egypt.",
                "phone": "+20221112222", "email": "info@deltapack.eg", "website": "https://deltapack.eg",
                "domain": "deltapack.eg", "address": "Cairo", "head_count": "100-200",
            },
            ["https://deltapack.eg/about"],
            [
                {
                    "signal_id": 1, "signal_type": "expansion", "evidence": "Opened a factory (date unknown)",
                    "evidence_url": "https://news.example.com/undated", "source": "live_search",
                    "published_date": None, "collected_at": datetime(2026, 12, 28, tzinfo=timezone.utc),
                },
            ],
        )
        check(svc_in.evidence[0].observed_date is None, "scorer_input passes None when published_date is missing")
        d_undated = recency_decay(None, reference_date=REF_DATE)
        d_2014 = recency_decay("2014-05-01", reference_date=REF_DATE)
        check(abs(d_undated - 0.3) < 1e-6 and d_2014 == 0.0, f"undated decay=0.3 ({d_undated}) and 2014 decay=0.0 ({d_2014})")

        old_2014_sig = EvidenceRecord(
            evidence_id="sig_2014", signal_type="expansion", claim="Opened factory in 2014",
            source_url="https://news.example.com/2014", snippet="Opened factory in 2014",
            observed_date="2014-05-01", source_name="live_search", trust_weight=0.85,
        )
        old_agent = NeedScorerAgent(
            api_key="",
            signal_provider=InMemorySignalProvider(signals_by_key={"d:domty.org|EG": [old_2014_sig]}),
            reference_date=REF_DATE,
        )
        old_resp = run(old_agent.score(natpack, [m_lead], use_llm=False))
        check(
            old_resp.leads[0].breakdown.timing == 0.0 and "2014" not in old_resp.leads[0].why_now,
            "signal from 2014 gives 0 timing points and no false why_now",
        )

        # Hallucinated quote, future date, >24m date, and unusable LLM answer -> refused (no word-match fallback)
        def _fetch_factory(q):
            return [{
                "title": "Acme Packaging opens a new factory in Cairo",
                "content": "Expansion announced in Egypt.",
                "url": "https://news.example.com/acme-factory",
                "publishedDate": "2026-11-01",
            }]

        async def _llm_bad_quote(system, data, model=None, max_tokens=900, **kwargs):
            return {"results": [{"id": 1, "same_company": True, "confidence": 0.9, "is_event": True, "type": "expansion", "date": "2026-11-01", "quote": "completely invented quote"}]}

        _llm.ask_json = _llm_bad_quote
        bad_q, ok_q = run(search_company_signals(case_lead, fetcher=_fetch_factory, max_queries=1, reference_date=REF_DATE))
        check(ok_q and bad_q == [], "quote not present in text is refused")

        async def _llm_future_date(system, data, model=None, max_tokens=900, **kwargs):
            return {"results": [{"id": 1, "same_company": True, "confidence": 0.9, "is_event": True, "type": "expansion", "date": "2027-06-01", "quote": "opens a new factory"}]}

        _llm.ask_json = _llm_future_date
        fut_s, ok_f = run(search_company_signals(case_lead, fetcher=_fetch_factory, max_queries=1, reference_date=REF_DATE))
        check(ok_f and fut_s == [], "future-dated signal is refused")

        async def _llm_stale_date(system, data, model=None, max_tokens=900, **kwargs):
            return {"results": [{"id": 1, "same_company": True, "confidence": 0.9, "is_event": True, "type": "expansion", "date": "2024-01-01", "quote": "opens a new factory"}]}

        _llm.ask_json = _llm_stale_date
        stale_s, ok_s = run(search_company_signals(case_lead, fetcher=_fetch_factory, max_queries=1, reference_date=REF_DATE))
        check(ok_s and stale_s == [], "signal older than 24 months is refused")

        async def _llm_unusable(system, data, model=None, max_tokens=900, **kwargs):
            raise ValueError("the LLM gave no JSON")

        _llm.ask_json = _llm_unusable
        bad_s, ok_bad = run(search_company_signals(case_lead, fetcher=_fetch_factory, max_queries=1, reference_date=REF_DATE))
        check(not ok_bad and bad_s == [], "unusable LLM answer gives no signal (never falls back to word matching)")

        async def _llm_wrong_shape(system, data, model=None, max_tokens=900, **kwargs):
            return {"oops": "not a list"}

        _llm.ask_json = _llm_wrong_shape
        shape_s, ok_shape = run(search_company_signals(case_lead, fetcher=_fetch_factory, max_queries=1, reference_date=REF_DATE))
        check(not ok_shape and shape_s == [], "wrong JSON shape gives no signal (never falls back to word matching)")
    finally:
        _llm.available, _llm.ask_json = _orig_llm_avail, _orig_ask_json

    def broken_fetch(query: str):
        raise ConnectionError("SearXNG offline")

    down_searcher = LiveSignalSearcher(fetcher=broken_fetch, min_interval_seconds=0.0)
    check(run(down_searcher.search_lead_async(adapted_a4)) == [], "async LiveSignalSearcher degrades cleanly when SearXNG is down")
    down_res, down_ok = run(search_company_signals(adapted_a4, fetcher=broken_fetch, max_queries=1, reference_date=REF_DATE))
    check(not down_ok and down_res == [], "search_company_signals returns ([], False) when SearXNG is down")

    # 8. Batched concurrent LLM execution & PII scrubbing on LLM outputs (mocked AsyncOpenAI)
    print("\n-- 8. batched concurrent LLM path & LLM output PII scrubbing")
    llm_calls: list[str] = []

    class _FakeCompletions:
        async def create(self, **kwargs):
            sys_prompt = kwargs["messages"][0]["content"]
            user_payload = json.loads(kwargs["messages"][1]["content"])
            if "NeedRubric" in sys_prompt:
                llm_calls.append("rubric")
                body = {"ideal_buyer_summary": "Regulated liquid & food fillers needing ISO bottles."}
            elif "results" in sys_prompt and "direct_offering_match" in sys_prompt:
                llm_calls.append(f"batch_fit:{len(user_payload['leads'])}")
                body = {
                    "results": [
                        {
                            "company_id": item["company_id"],
                            "direct_offering_match": 0.95,
                            "segment_alignment": 0.9,
                            "is_competitor": False,
                            "evidence_claims": [
                                {
                                    "text": f"Verified fit for {item['company_name']} (contact leak@pharmax.com)",
                                    "evidence_id": item["evidence_pool"][0]["evidence_id"],
                                    "category": "product_fit",
                                },
                                {
                                    "text": "Hallucinated claim with fake ev_999",
                                    "evidence_id": "ev_999",
                                    "category": "expansion",
                                },
                            ],
                            "risks": ["Call +201009998877 or email ceo.name@pharmax.com (unconfirmed)"],
                        }
                        for item in user_payload["leads"]
                    ]
                }
            else:
                llm_calls.append(f"batch_narr:{len(user_payload['leads'])}")
                body = {
                    "results": [
                        {
                            "company_id": item["company_id"],
                            "why_now": "Expanding liquid capacity; reach john.doe@pharmax.com now.",
                            "pitch_angle": "Lead with ISO 7 bottles; call +201112223344.",
                        }
                        for item in user_payload["leads"]
                    ]
                }
            msg = types.SimpleNamespace(content=json.dumps(body))
            usage = types.SimpleNamespace(prompt_tokens=100, completion_tokens=50, total_tokens=150)
            return types.SimpleNamespace(choices=[types.SimpleNamespace(message=msg)], usage=usage)

    fake_client = types.SimpleNamespace(chat=types.SimpleNamespace(completions=_FakeCompletions()))
    llm_agent = NeedScorerAgent(
        api_key="fake-key-for-mock",
        llm_batch_size=2,
        max_concurrency=2,
        cost_per_1m_input_usd=1.0,
        cost_per_1m_output_usd=2.0,
        reference_date=REF_DATE,
    )
    llm_agent._client = fake_client  # type: ignore[assignment]
    llm_agent.rubric_builder._client = fake_client  # type: ignore[assignment]

    llm_resp = run(llm_agent.score(natpack, [a4_payload, m_lead], use_llm=True))
    check(
        llm_resp.run.mode == "llm" and llm_calls == ["rubric", "batch_fit:2", "batch_narr:2"],
        f"batched LLM mode uses 3 total API calls for 2 leads instead of 5 ({llm_calls})",
    )
    check(
        llm_resp.run.telemetry.llm_calls == 3
        and llm_resp.run.telemetry.llm_total_tokens == 450
        and llm_resp.run.telemetry.estimated_cost_usd > 0,
        f"telemetry tracks LLM calls, tokens, and cost ({llm_resp.run.telemetry.model_dump()})",
    )
    top_llm = llm_resp.leads[0]
    check(
        "john.doe@pharmax.com" not in top_llm.why_now
        and "+201112223344" not in top_llm.pitch_angle
        and all("ceo.name@pharmax.com" not in r and "+201009998877" not in r for r in top_llm.risks)
        and top_llm.xai.dropped_unverified_claims >= 1,
        "LLM outputs pass PII scrubber and Faithfulness Gate drops fake ev_999",
    )

    # 9. FeedbackStore, WeightCalibrator & graceful Postgres fallbacks
    print("\n-- 9. feedback store, weight calibration & Postgres fallbacks")
    with PostgresSignalProvider(dsn="") as pg_empty:
        check(not pg_empty.is_ready and pg_empty.fetch_signals(["x"]) == {},
              "PostgresSignalProvider context manager degrades gracefully with no DSN")
    with PostgresFeedbackStore(dsn="") as pg_fb_empty:
        check(not pg_fb_empty.is_ready and pg_fb_empty.load() == [],
              "PostgresFeedbackStore context manager degrades gracefully with no DSN")
    schema_sql = ROOT / "shared" / "db" / "sql" / "signals.sql"
    check(schema_sql.exists() and "analytics.fact_signal" in schema_sql.read_text(encoding="utf-8"),
          "shared/db/sql/signals.sql defines analytics.fact_signal for Postgres")

    with tempfile.TemporaryDirectory(prefix="jusoor_scorer_test_") as td:
        fb_store = FeedbackStore(Path(td) / "outcomes.jsonl")
        for i in range(12):
            fb_store.record(
                LeadOutcome(
                    company_id=f"win-{i}",
                    sector="packaging",
                    outcome="deal",
                    feature_vector={"product_fit": 30, "timing": 28, "size": 12, "reachability": 9, "confidence": 8},
                )
            )
            fb_store.record(
                LeadOutcome(
                    company_id=f"loss-{i}",
                    sector="packaging",
                    outcome="not_interested",
                    feature_vector={"product_fit": 28, "timing": 2, "size": 10, "reachability": 8, "confidence": 6},
                )
            )
        loaded = fb_store.load(sector="packaging")
        check(len(loaded) == 24, "FeedbackStore persists and reloads JSONL outcomes")
        calibrator = WeightCalibrator(learning_rate=0.4, l2_penalty=0.1, epochs=300)
        base_wp = WeightProfile()
        new_wp, report = calibrator.fit(loaded, base_wp, sector="packaging")
        check(
            abs(
                new_wp.product_fit_max
                + new_wp.timing_max
                + new_wp.size_max
                + new_wp.reachability_max
                + new_wp.confidence_max
                - 100.0
            )
            < 0.05,
            "calibrated positive weight caps still sum to 100.0",
        )
        check(
            report.weight_deltas["timing"] > 0
            and new_wp.timing_weights["expansion"] > base_wp.timing_weights["expansion"],
            f"timing cap and per-signal timing_weights scale upward together ({report.weight_deltas})",
        )
        check(report.precision_at_10_after >= 0.8 and report.ndcg_at_10_after >= 0.8,
              f"ranking metrics computed (P@10={report.precision_at_10_after}, NDCG@10={report.ndcg_at_10_after})")

        wp_path = Path(td) / "weights.json"
        new_wp.save(wp_path)
        reloaded_wp = WeightProfile.load(wp_path)
        check(reloaded_wp.version == new_wp.version and reloaded_wp.timing_max == new_wp.timing_max,
              "WeightProfile save/load round-trip succeeds")

    # 9b. Golden Credits, Eval Harness, HTML XAI Dashboard & API/Workflow Integration
    print("\n-- 9b. golden credits, eval metrics, HTML XAI report & API/workflow checks")
    silver_lead = MatchedLead(
        id="d:silver-food.eg|EG",
        company_name="Silver Food Co",
        tier="silver",
        category="Food Manufacturing",
        country="EG",
        location="Cairo",
        description="Food manufacturer packing sauces and juices in plastic bottles.",
        phone="+20229990001",
        website="https://silver-food.eg",
        source_urls=["https://silver-food.eg/about"],
        explanation="Silver lead.",
        fields_for_agent3=["email"],
    )
    golden_lead_2 = MatchedLead(
        id="d:golden-cosmetics.eg|EG",
        company_name="Golden Cosmetics Egypt",
        tier="golden",
        category="Cosmetics",
        subcategories=["shampoo", "lotion"],
        country="EG",
        location="Alexandria",
        description="Cosmetics factory producing shampoos and skincare lotions in tubes and bottles.",
        phone="+20339990002",
        email="info@golden-cosmetics.eg",
        website="https://golden-cosmetics.eg",
        source_urls=["https://golden-cosmetics.eg/about"],
        explanation="Golden lead.",
        fields_for_agent3=[],
    )
    credit_policy = GoldenCreditPolicy(golden_only=True, max_credits=2, credit_cost_per_lead=1)
    gc_resp = run(
        scored_agent.score(
            natpack,
            [silver_lead, m_lead, golden_lead_2, a4_payload],
            use_llm=False,
            credit_policy=credit_policy,
        )
    )
    gc_skips = {sk.company_id: sk.reason for sk in gc_resp.skipped_leads}
    check(
        gc_resp.run.credits.golden_only is True
        and gc_resp.run.credits.allocated == 2
        and gc_resp.run.credits.used == 2
        and gc_resp.run.credits.remaining == 0
        and gc_resp.run.credits.golden_leads_scored == 2
        and gc_skips.get("d:silver-food.eg|EG") == "non_golden_tier"
        and gc_skips.get("d:pharma-x.com|EG") == "insufficient_golden_credits",
        "GoldenCreditPolicy filters non-golden, prioritizes golden tier, and caps credits accurately",
    )

    # Eval metrics (ranking quality, evidence precision, efficiency)
    eval_outcomes = [
        LeadOutcome(company_id=ranked.leads[0].company_id, outcome="deal"),
        LeadOutcome(company_id=ranked.leads[1].company_id, outcome="replied"),
        LeadOutcome(company_id=ranked.leads[2].company_id, outcome="not_interested"),
        LeadOutcome(company_id=ranked.leads[3].company_id, outcome="not_interested"),
    ]
    rank_eval = evaluate_ranking(ranked, eval_outcomes, k=2)
    check(
        rank_eval.evaluated_leads == 4 and rank_eval.precision_at_k >= 0.5 and rank_eval.lift_vs_random >= 2.0,
        f"evaluate_ranking computes P@k, lift vs random, and NDCG ({rank_eval.model_dump()})",
    )
    audit_items = sample_evidence_audit(ranked, sample_size=3, seed=7)
    for idx, item in enumerate(audit_items):
        item.is_fact_true = True
        item.is_about_this_company = (idx != 2)
    ev_prec = compute_evidence_precision(audit_items)
    check(ev_prec["reviewed"] == 3 and abs(ev_prec["precision"] - (2 / 3)) < 0.01,
          f"evidence audit sampling & precision work ({ev_prec})")
    eff = summarize_efficiency(llm_resp)
    check(eff["llm_total_tokens"] == 450 and eff["tokens_per_lead"] == 225.0 and eff["cost_per_lead_usd"] > 0,
          f"summarize_efficiency computes per-lead metrics ({eff})")

    # HTML XAI dashboard (LTR, RTL, XSS escaping)
    xss_lead = dict(a4_payload)
    xss_lead["company_name"] = '<script>alert("xss")</script> Safe Pharma'
    xss_resp = run(scored_agent.score(natpack, [xss_lead], use_llm=False, credit_policy=GoldenCreditPolicy(golden_only=True, max_credits=5)))
    html_en = render_html_report(xss_resp)
    html_ar = render_html_report(ar_resp)
    check(
        'dir="ltr"' in html_en
        and "<script>alert" not in html_en
        and "&lt;script&gt;alert" in html_en
        and "Golden Credits" in html_en
        and "Shapley Waterfall" in html_en,
        "render_html_report produces XSS-safe LTR HTML XAI dashboard with credits & waterfall bars",
    )
    check('dir="rtl"' in html_ar and "الرصيد الذهبي" in html_ar,
          "render_html_report switches to RTL layout for Arabic runs")

    # Workflow file syntax check (always runs with stdlib only)
    import py_compile  # noqa: E402
    wf_path = ROOT / "workflow" / "run_workflow.py"
    py_compile.compile(str(wf_path), doraise=True)
    wf_src = wf_path.read_text(encoding="utf-8")
    check(
        "--golden-only" in wf_src and "--max-credits" in wf_src and "scored_report.html" in wf_src,
        "workflow/run_workflow.py compiles cleanly with Agent 5 & golden-credit flags",
    )

    # 9c. Live Source URL Validation, Placeholder Rejection & Safe Repair
    print("\n-- 9c. URL placeholder detection, validation & safe repair")
    check(
        is_placeholder_url("https://example.com")
        and is_placeholder_url("https://news.example.com/article")
        and is_placeholder_url("https://staging.foo.test/page")
        and is_placeholder_url("http://localhost:8000/test")
        and is_placeholder_url("http://127.0.0.1:8080/health")
        and not is_placeholder_url("https://domty.org/about-us/")
        and not is_placeholder_url("https://www.evapharma.com/en"),
        "is_placeholder_url flags RFC 2606/local hosts and allows real domains",
    )

    called_urls: list[str] = []

    def _fake_fetcher(url: str) -> tuple[int, str, str]:
        called_urls.append(url)
        table = {
            "https://ok-site.org/": (200, "https://ok-site.org/", ""),
            "https://redir-site.org/about": (200, "https://redir-site.org/about-us/", ""),
            "https://sub404.org/old-page": (404, "https://sub404.org/old-page", "http_404"),
            "https://sub404.org/": (200, "https://sub404.org/", ""),
            "http://upgrade.org/info": (0, "", "URLError: connection refused"),
            "https://upgrade.org/info": (200, "https://upgrade.org/info", ""),
            "https://protected.org/jobs": (403, "https://protected.org/jobs", "http_403"),
            "https://ratelimited.org/api": (429, "https://ratelimited.org/api", "http_429"),
            "https://dead-root.org/": (404, "https://dead-root.org/", "http_404"),
            "https://dns-fail.org/": (0, "", "URLError: NXDOMAIN"),
        }
        return table.get(url, (0, "", "unknown_url"))

    val_map = run(
        validate_urls_async(
            [
                "https://ok-site.org/",
                "https://redir-site.org/about",
                "https://sub404.org/old-page",
                "http://upgrade.org/info",
                "https://protected.org/jobs",
                "https://ratelimited.org/api",
                "https://dead-root.org/",
                "https://dns-fail.org/",
                "https://news.example.com/fake",
                "not-a-valid-url",
            ],
            fetcher=_fake_fetcher,
        )
    )
    check(
        val_map["https://ok-site.org/"].status == "ok"
        and val_map["https://redir-site.org/about"].status == "repaired"
        and val_map["https://redir-site.org/about"].final_url == "https://redir-site.org/about-us/"
        and val_map["https://sub404.org/old-page"].status == "repaired"
        and val_map["https://sub404.org/old-page"].final_url == "https://sub404.org/"
        and val_map["http://upgrade.org/info"].status == "repaired"
        and val_map["http://upgrade.org/info"].final_url == "https://upgrade.org/info"
        and val_map["https://protected.org/jobs"].status == "bot_blocked"
        and val_map["https://ratelimited.org/api"].status == "bot_blocked"
        and val_map["https://dead-root.org/"].status == "dead"
        and val_map["https://dns-fail.org/"].status == "dead"
        and val_map["https://news.example.com/fake"].status == "placeholder"
        and "https://news.example.com/fake" not in called_urls
        and val_map["not-a-valid-url"].status == "dead",
        "validate_urls_async handles ok, redirect, 404 homepage fallback, http->https, 403/429 bot_blocked, dead & placeholder",
    )

    val_sig_provider = InMemorySignalProvider(
        signals_by_key={
            "d:val-test.org|EG": [
                EvidenceRecord(
                    evidence_id="sig_fake_ph",
                    signal_type="expansion",
                    claim="Fake placeholder expansion news",
                    source_url="https://news.example.com/fake",
                    observed_date="2026-11-01",
                    source_name="fake",
                ),
                EvidenceRecord(
                    evidence_id="sig_dead_url",
                    signal_type="tender",
                    claim="Dead tender link",
                    source_url="https://dns-fail.org/",
                    observed_date="2026-11-01",
                    source_name="dead",
                ),
                EvidenceRecord(
                    evidence_id="sig_redir_ok",
                    signal_type="hiring",
                    claim="Hiring packaging engineer in Cairo",
                    source_url="https://redir-site.org/about",
                    observed_date="2026-11-01",
                    source_name="careers",
                ),
            ]
        }
    )
    val_lead = {
        "company_key": "d:val-test.org|EG",
        "company_name": "Val Test Pharma",
        "country": "EG",
        "city": "Cairo",
        "industry": "Pharmaceuticals",
        "description": "Pharmaceutical manufacturer producing syrups and liquid medicines in bottles.",
        "products": ["syrups", "bottles"],
        "website": "https://dead-root.org/",
        "source_urls": [
            "https://dead-root.org/",
            "https://redir-site.org/about",
            "https://news.example.com/fake",
        ],
        "status": "enriched",
        "tier": "golden",
        "identity_confidence": 0.9,
    }
    val_agent = NeedScorerAgent(
        api_key="",
        signal_provider=val_sig_provider,
        reference_date=REF_DATE,
        url_fetcher=_fake_fetcher,
    )
    val_resp = run(val_agent.score(natpack, [val_lead], use_llm=False, validate_urls=True))
    vl = val_resp.leads[0]
    vl_urls = [r.source_url for r in vl.reasons]
    val_html = render_html_report(val_resp)
    check(
        vl.contact.website is None
        and "https://redir-site.org/about-us/" in vl_urls
        and all("example.com" not in u for u in vl_urls)
        and all("dead-root.org" not in u for u in vl_urls)
        and all("dns-fail.org" not in u for u in vl_urls)
        and val_resp.run.telemetry.urls_checked == 4
        and val_resp.run.telemetry.urls_repaired == 1
        and val_resp.run.telemetry.urls_dropped == 3
        and "Source URLs" in val_html,
        "NeedScorerAgent(validate_urls=True) drops dead/placeholder URLs, repairs redirects, clears dead website & populates telemetry",
    )

    # 10. Live PostgreSQL + SearXNG integration checks (--live)
    if LIVE:
        print("\n-- 10. live PostgreSQL + SearXNG integration")
        dsn = os.getenv("JUSOOR_PG_DSN", "")
        if not dsn:
            check(False, "--live requires JUSOOR_PG_DSN to be set")
        else:
            try:
                import psycopg  # type: ignore[import-not-found]
            except ImportError:
                check(False, "--live requires psycopg (run with: --with 'psycopg[binary]' python -m tests.test_scorer --live)")
                psycopg = None

            if psycopg is not None:
                pharma_key = "test_live_scorer_pharma"
                rival_key = "test_live_scorer_rival"
                conn = psycopg.connect(dsn, autocommit=True)
                try:
                    conn.execute("DELETE FROM analytics.scorer_outcomes WHERE sector = 'test_live_scorer'")
                    conn.execute("DELETE FROM analytics.fact_signal WHERE company_key IN (%s, %s)", (pharma_key, rival_key))
                    conn.execute("DELETE FROM analytics.company_sources WHERE company_key IN (%s, %s)", (pharma_key, rival_key))
                    conn.execute("DELETE FROM core.companies WHERE company_key IN (%s, %s)", (pharma_key, rival_key))

                    conn.execute(
                        """
                        INSERT INTO core.companies (
                            company_key, normalized_name, company_name, country, city, industry,
                            domain, website, email, phone, head_count, description,
                            outreach_readiness, data_level
                        ) VALUES
                        (%s, 'livetestpharmax', 'Live Test Pharma X', 'EG', 'Cairo', 'Pharmaceuticals',
                         'livetest-pharmax.example', 'https://livetest-pharmax.example', 'info@livetest-pharmax.example',
                         '+20224445555', '201-500',
                         'Pharmaceutical manufacturer producing syrups, suspensions, and liquid medicines in 100ml bottles.',
                         'high', 'gold'),
                        (%s, 'livetestrivalpack', 'Live Test Rival Pack', 'EG', 'Cairo', 'Plastic packaging manufacturer',
                         'livetest-rivalpack.example', 'https://livetest-rivalpack.example', 'sales@livetest-rivalpack.example',
                         '+20225551111', '201-500',
                         'Plastic packaging manufacturer with blow molding and extrusion lines making bottles and tubes.',
                         'high', 'gold')
                        """,
                        (pharma_key, rival_key),
                    )
                    conn.execute(
                        """
                        INSERT INTO analytics.company_sources (company_key, source, source_record_id, source_url)
                        VALUES
                        (%s, 'live_test', 'p1', 'https://livetest-pharmax.example/about'),
                        (%s, 'live_test', 'r1', 'https://livetest-rivalpack.example/about')
                        """,
                        (pharma_key, rival_key),
                    )
                    # Note: second row tests published_date with NULL published_text!
                    conn.execute(
                        """
                        INSERT INTO analytics.fact_signal (
                            company_key, signal_type, country, evidence, evidence_url, source, published_text, published_date
                        ) VALUES
                        (%s, 'expansion', 'EG', 'Announced a second production line for liquid syrups in October 2026',
                         'https://news.livetest.example/pharma-x-expansion', 'live_test', '2026-10-15', DATE '2026-10-15'),
                        (%s, 'hiring', 'EG', 'Hiring a packaging development engineer in Cairo',
                         'https://jobs.livetest.example/pharma-x-eng', 'live_test', NULL, DATE '2026-12-01')
                        """,
                        (pharma_key, pharma_key),
                    )

                    with PostgresSignalProvider(dsn=dsn) as pg_provider:
                        check(pg_provider.is_ready, "live PostgresSignalProvider detects analytics.fact_signal")
                        fetched_sigs = pg_provider.fetch_signals([pharma_key, rival_key])
                        check(
                            len(fetched_sigs.get(pharma_key, [])) == 2
                            and {s.observed_date for s in fetched_sigs[pharma_key]} == {"2026-10-15", "2026-12-01"},
                            "live PostgresSignalProvider reads both published_text and published_date columns",
                        )

                        # Pass empty source_urls to verify automatic hydration inside NeedScorerAgent.score()!
                        live_leads = [
                            {
                                "company_key": pharma_key,
                                "company_name": "Live Test Pharma X",
                                "country": "EG",
                                "city": "Cairo",
                                "industry": "Pharmaceuticals",
                                "description": "Pharmaceutical manufacturer producing syrups, suspensions, and liquid medicines in 100ml bottles.",
                                "products": ["syrups", "suspensions", "drops"],
                                "phone": "+20224445555",
                                "email": "info@livetest-pharmax.example",
                                "website": "https://livetest-pharmax.example",
                                "company_size": "201-500",
                                "source_urls": [],
                                "status": "enriched",
                                "identity_confidence": 0.92,
                            },
                            {
                                "company_key": rival_key,
                                "company_name": "Live Test Rival Pack",
                                "country": "EG",
                                "city": "Cairo",
                                "industry": "Plastic packaging manufacturer",
                                "description": "Plastic packaging manufacturer with blow molding and extrusion lines making bottles and tubes.",
                                "products": ["plastic bottles", "tubes"],
                                "phone": "+20225551111",
                                "email": "sales@livetest-rivalpack.example",
                                "website": "https://livetest-rivalpack.example",
                                "company_size": "201-500",
                                "source_urls": [],
                                "status": "enriched",
                                "identity_confidence": 0.9,
                            },
                        ]
                        live_agent = NeedScorerAgent(api_key="", signal_provider=pg_provider, reference_date=REF_DATE)
                        live_resp = run(live_agent.score(natpack, live_leads, use_llm=False))
                        check(
                            len(live_resp.leads) == 2
                            and live_resp.leads[0].company_id == pharma_key
                            and live_resp.leads[0].band == "hot"
                            and live_resp.leads[0].breakdown.timing >= 20.0
                            and live_resp.leads[1].breakdown.negative <= -30.0,
                            f"live end-to-end Postgres scoring ranks HOT buyer ({live_resp.leads[0].need_score}) above competitor ({live_resp.leads[1].need_score})",
                        )
                        check(
                            any(r.source_url == "https://livetest-pharmax.example/about" for r in live_resp.leads[0].reasons)
                            or "https://livetest-pharmax.example/about" in [r.source_url for r in live_resp.leads[0].reasons],
                            "live NeedScorerAgent auto-hydrated analytics.company_sources URLs from Postgres",
                        )
                        check(
                            all(
                                math.isclose(
                                    sum(c.shap_delta for c in l.xai.feature_contributions),
                                    l.xai.raw_score - l.xai.base_score,
                                    abs_tol=1e-2,
                                )
                                for l in live_resp.leads
                            ),
                            "live Postgres scoring satisfies exact Shapley additivity",
                        )
                        live_md = render_markdown_report(live_resp)
                        check("Live Test Pharma X" in live_md and "news.livetest.example" in live_md,
                              "live Markdown XAI report includes Postgres signal citation")

                    with PostgresFeedbackStore(dsn=dsn) as pg_fb:
                        check(pg_fb.is_ready, "live PostgresFeedbackStore detects analytics.scorer_outcomes")
                        inserted = pg_fb.record(
                            LeadOutcome(
                                company_id=pharma_key,
                                sector="test_live_scorer",
                                outcome="meeting",
                                reason="Interested in ISO 7 bottles",
                                feature_vector={"product_fit": 33.5, "timing": 24.7, "size": 12.8, "reachability": 10.0, "confidence": 9.2},
                            )
                        )
                        reloaded_outcomes = pg_fb.load(sector="test_live_scorer")
                        check(
                            inserted and len(reloaded_outcomes) == 1 and reloaded_outcomes[0].outcome == "meeting",
                            "live PostgresFeedbackStore record/load round-trip succeeds",
                        )
                finally:
                    conn.execute("DELETE FROM analytics.scorer_outcomes WHERE sector = 'test_live_scorer'")
                    conn.execute("DELETE FROM analytics.fact_signal WHERE company_key IN (%s, %s)", (pharma_key, rival_key))
                    conn.execute("DELETE FROM analytics.company_sources WHERE company_key IN (%s, %s)", (pharma_key, rival_key))
                    conn.execute("DELETE FROM core.companies WHERE company_key IN (%s, %s)", (pharma_key, rival_key))
                    conn.close()

        # Live SearXNG HTTP reachability check (async non-blocking path)
        searxng_url = os.getenv("JUSOOR_SEARXNG_URL", "http://127.0.0.1:8888")
        live_searcher = LiveSignalSearcher(
            base_url=searxng_url,
            min_interval_seconds=0.0,
            max_queries_per_lead=1,
            budget_seconds=12.0,
        )
        live_searcher.reset_budget()
        _ = run(live_searcher.search_lead_async(adapted_a3))
        check(
            not live_searcher._unavailable,
            f"live SearXNG responded over async HTTP JSON API at {searxng_url}",
        )

    # 10. Scale-adaptive Silver+ qualification & Silver / Promoted / Signal XAI
    print("\n-- 10. Silver+ scale estimator, essentials gate & promotion/signal XAI")
    from agents.scorer import (
        SilverXAIEngine,
        estimate_company_scale,
        qualifies_silver_plus,
        silver_weight_profile,
    )

    ent_co = {
        "company_name": "Nile Industrial Group S.A.E",
        "country": "EG",
        "city": "Cairo",
        "industry": "Plastics & Packaging",
        "phone": "+20223334444",
        "email": "info@nilegroup.com.eg",
        "website": "https://nilegroup.com.eg",
        "domain": "nilegroup.com.eg",
        "industry_source": "page",
    }
    sme_co = {
        "company_name": "Alexandria Cartons Co",
        "country": "EG",
        "city": "Alexandria",
        "industry": "Plastics & Packaging",
        "phone": "+2034445555",
        "email": "sales@alexcartons.eg",
    }
    micro_co = {
        "company_name": "مصنع الطوب بركس اند بلوكس",
        "country": "EG",
        "city": "Giza",
        "industry": "Business and Professional Services > Factory",
        "phone": "+201001234567",
    }
    social_co = {
        "company_name": "Local Packaging Shop",
        "country": "EG",
        "city": "Cairo",
        "industry": "Plastics & Packaging",
        "phone": "+201001234568",
        "domain": "facebook.com",
        "website": "https://www.facebook.com/localpack",
    }
    b2c_co = {
        "company_name": "Pizza House",
        "country": "EG",
        "city": "Cairo",
        "industry": "restaurant",
        "phone": "+20223335555",
        "email": "info@pizzahouse.eg",
        "website": "https://pizzahouse.eg",
        "domain": "pizzahouse.eg",
    }

    s_ent, _ = estimate_company_scale(ent_co, source_count=2, sources={"dalileg_com", "web_discovery"})
    s_sme, _ = estimate_company_scale(sme_co, source_count=1, sources={"dalileg_com"})
    s_micro, _ = estimate_company_scale(micro_co, source_count=1, sources={"overture_places"})
    s_social, _ = estimate_company_scale(social_co, source_count=1, sources={"overture_places"})
    check(
        s_ent == "mid_enterprise" and s_sme == "sme" and s_micro == "micro_sme" and s_social == "micro_sme",
        f"proxy scale estimator classifies accurately (ent={s_ent}, sme={s_sme}, micro={s_micro}, social={s_social})",
    )

    ok_micro_sme, _, _ = qualifies_silver_plus(micro_co, client_scale_tier="sme", target_terms={"factory"})
    ok_micro_ent, _, _ = qualifies_silver_plus(micro_co, client_scale_tier="enterprise", target_terms={"factory"})
    ok_micro_mid, _, _ = qualifies_silver_plus(micro_co, client_scale_tier="mid_market", target_terms={"factory"})
    ok_b2c_pkg, _, _ = qualifies_silver_plus(b2c_co, client_scale_tier="sme", target_terms={"packaging", "plastics"})
    ok_b2c_kit, _, _ = qualifies_silver_plus(b2c_co, client_scale_tier="sme", target_terms={"restaurant", "kitchen"})
    check(
        ok_micro_sme and not ok_micro_ent and not ok_micro_mid,
        "phone-only micro_sme factory allowed ONLY for sme clients",
    )
    check(
        not ok_b2c_pkg and ok_b2c_kit,
        "B2C restaurant blocked for packaging client but allowed when client targets restaurants",
    )

    # SilverXAIEngine cap at 69, dual invariants, micro_sme phone reachability fairness
    silver_lead = ScorerLeadInput(
        company_id="sil_1",
        company_name="Delta Food & Dairy Group",
        country="EG",
        city="Cairo",
        industry="Food & Beverage",
        phone="+20225556666",
        email="info@deltafood.eg",
        website="https://deltafood.eg",
        domain="deltafood.eg",
        source_urls=["https://deltafood.eg/", "https://dir.example.eg/delta"],
        tier="silver",
        estimated_scale="mid_enterprise",
    )
    sil_agent = NeedScorerAgent(
        api_key="",
        signal_provider=InMemorySignalProvider(signals_by_key={"sil_1": [fresh_sig, tender_sig]}),
        reference_date=REF_DATE,
    )
    sil_resp = run(sil_agent.score(natpack, [silver_lead], use_llm=False))
    sil_scored = sil_resp.leads[0]
    check(
        sil_scored.need_score <= 69
        and sil_scored.band != "hot"
        and sil_scored.xai.promotion is not None
        and sil_scored.xai.promotion.xai_track == "silver_plus"
        and sil_scored.xai.promotion.score_cap == 69,
        f"Silver+ lead capped at 69 and never HOT (score={sil_scored.need_score}, band={sil_scored.band})",
    )
    check(
        math.isclose(
            sum(c.shap_delta for c in sil_scored.xai.feature_contributions),
            sil_scored.xai.raw_score - sil_scored.xai.base_score,
            abs_tol=1e-2,
        )
        and math.isclose(
            sil_scored.breakdown.product_fit + sil_scored.breakdown.timing + sil_scored.breakdown.size
            + sil_scored.breakdown.reachability + sil_scored.breakdown.confidence + sil_scored.breakdown.negative,
            sil_scored.xai.raw_score,
            abs_tol=0.05,
        ),
        "SilverXAIEngine satisfies exact dual Glass-Box additivity & Shapley invariants",
    )

    micro_lead = ScorerLeadInput(
        company_id="sil_micro",
        company_name="مصنع عبوات بلاستيك",
        country="EG",
        city="Giza",
        industry="Food & Beverage",
        phone="+201001234567",
        source_urls=["https://dir.example.eg/micro"],
        tier="silver",
        estimated_scale="micro_sme",
    )
    micro_resp = run(NeedScorerAgent(api_key="", reference_date=REF_DATE).score(natpack, [micro_lead], use_llm=False))
    check(
        micro_resp.leads and micro_resp.leads[0].breakdown.reachability == 13.0,
        f"micro_sme phone-only Silver+ gets 13/15 reachability without website/email penalty ({micro_resp.leads[0].breakdown.reachability})",
    )

    # Promoted Silver -> Gold XAI
    promoted_lead = m_lead_copy = adapted_a3.model_copy(deep=True)
    promoted_lead.promoted_from_silver = True
    promoted_lead.previous_score = 52
    promoted_lead.previous_band = "warm"
    promoted_lead.estimated_scale = "mid_enterprise"
    prom_resp = run(NeedScorerAgent(api_key="", reference_date=REF_DATE).score(natpack, [promoted_lead], use_llm=False))
    prom_xai = prom_resp.leads[0].xai.promotion
    check(
        prom_xai is not None
        and prom_xai.xai_track == "promoted_gold"
        and prom_xai.promoted_from_silver is True
        and prom_xai.previous_score == 52
        and prom_xai.score_delta == prom_resp.leads[0].need_score - 52
        and "69" in prom_xai.promotion_summary,
        f"promoted_gold XAI tracks before/after delta ({prom_xai.previous_score} -> {prom_resp.leads[0].need_score})",
    )

    # Signal-promoted Gold XAI
    sig_gold = adapted_a4.model_copy(deep=True)
    sig_gold_resp = run(
        NeedScorerAgent(
            api_key="",
            signal_provider=InMemorySignalProvider(signals_by_key={sig_gold.company_id: [fresh_sig, tender_sig]}),
            reference_date=REF_DATE,
        ).score(natpack, [sig_gold], use_llm=False)
    )
    sg_lead = sig_gold_resp.leads[0]
    sg_promo = sg_lead.xai.promotion
    check(
        sg_promo is not None
        and sg_promo.xai_track == "signal_promoted"
        and sg_promo.signal_boost_points > 0
        and sg_promo.score_without_signals is not None
        and sg_promo.score_without_signals < sg_lead.need_score
        and len(sg_promo.verified_signals) >= 1,
        f"signal_promoted XAI records lift ({sg_promo.score_without_signals} -> {sg_lead.need_score}, +{sg_promo.signal_boost_points} pts)",
    )

    print("\n" + ("all scorer checks passed" if not FAIL else f"{len(FAIL)} FAILED:\n  " + "\n  ".join(FAIL)))
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
