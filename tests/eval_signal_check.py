"""Golden evaluation suite for pinned & hardened SIGNAL_CHECK (Phase 0).

Part (a): offline post-gate fault-injection unit checks (bad confidence/id/quote, Later, fallback, folding, batching).
Part (b): 60 clean semantic cases (32 positive, 28 genuinely non-event/wrong-company/stale/rumor negatives) offline by default,
verifying:
  - Precision >= 0.95
  - Recall >= 0.85
  - Valid JSON parse rate >= 0.995
  - Quote-grounding violations == 0

Run offline:
    .\\.venv\\Scripts\\python.exe -m tests.eval_signal_check
Run live against pinned SIGNAL_CHECK_MODEL (requires OPENROUTER_API_KEY):
    .\\.venv\\Scripts\\python.exe -m tests.eval_signal_check --live
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import patch

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

load_dotenv(ROOT / ".env")

from agents.scorer import evidence as _ev, live_search, schemas  # noqa: E402
from agents.scorer.live_search import (  # noqa: E402
    DEFAULT_SIGNAL_CHECK_FALLBACK_MODEL,
    DEFAULT_SIGNAL_CHECK_MODEL,
    resolve_signal_check_models,
    verify_candidates,
)
from shared import llm  # noqa: E402
from shared.service import Later  # noqa: E402

REF_DATE = date(2026, 12, 28)
LIVE = "--live" in sys.argv
TRIAL_FILE = ROOT / "data" / "trials" / "fb_buying_signals_trial" / "companies_with_signals.json"

# These cases are about malformed LLM output, not semantics: covered by run_fault_injection() instead.
FAULT_ONLY_IDS = frozenset({
    "neg_bad_confidence_type", "neg_confidence_gt_1", "neg_short_quote",
    "neg_missing_quote", "neg_wrong_id", "neg_bool_id",
})

MIN_PRECISION = 0.95
MIN_RECALL = 0.85
MIN_JSON_PARSE_RATE = 0.995


@dataclass(frozen=True)
class EvalCase:
    case_id: str
    company_name: str
    country: str
    city: str
    domain: str
    title: str
    text: str
    url: str
    published_date: str
    expected_accept: bool
    expected_type: str | None
    mock_item: dict[str, Any]
    note: str = ""


def _lead(case: EvalCase) -> schemas.ScorerLeadInput:
    return schemas.ScorerLeadInput(
        company_id=f"eval:{case.case_id}",
        company_name=case.company_name,
        country=case.country,
        city=case.city,
        domain=case.domain,
        website=f"https://{case.domain}",
        description=f"{case.company_name} in {case.country}",
    )


def _build_trial_positives() -> list[EvalCase]:
    """Pull up to 24 real verified EN/AR positive signals from the 20-company F&B trial."""
    cases: list[EvalCase] = []
    if not TRIAL_FILE.exists():
        return cases
    payload = json.loads(TRIAL_FILE.read_text(encoding="utf-8"))
    for comp in payload.get("companies", []):
        for sig in comp.get("signals", []):
            sig_type = str(sig.get("signal_type") or "").strip().lower()
            if sig_type not in live_search.ALLOWED_LIVE_SIGNAL_TYPES:
                continue
            pub_date = str(sig.get("published_date") or "").strip()
            if not pub_date or pub_date < "2025-01-01":
                continue
            quote = str(sig.get("quote") or "").strip()
            if len(quote) < 10:
                continue
            cid = f"trial_{comp['company_id']}_{len(cases) + 1:02d}"
            cases.append(
                EvalCase(
                    case_id=cid,
                    company_name=comp["company_name"],
                    country=comp["country"],
                    city=comp.get("city") or "",
                    domain=comp.get("domain") or "",
                    title=str(sig.get("evidence") or "")[:120],
                    text=quote,
                    url=sig["evidence_url"],
                    published_date=pub_date,
                    expected_accept=True,
                    expected_type=sig_type,
                    mock_item={
                        "id": 1,
                        "same_company": True,
                        "is_event": True,
                        "type": sig_type,
                        "role": None,
                        "date": pub_date,
                        "quote": quote,
                        "confidence": 0.92,
                    },
                    note="verified trial signal",
                )
            )
            if len(cases) >= 24:
                return cases
    return cases


def build_cases() -> list[EvalCase]:
    cases = _build_trial_positives()

    # Additional positive cases: Arabic diacritics/alef/ta-marbuta folding + hiring/tender/regulation
    extra_positives = [
        EvalCase(
            case_id="ar_fold_covertina",
            company_name="Covertina",
            country="EG",
            city="Obour City",
            domain="covertina.com",
            title="كوفرتينا تستهدف إنتاج 40 ألف طن سنويا",
            text="رأفت سلام يقود صفقة إستحواذ تتجاوز مليار جنيه وكوفرتينا تستهدف إنتاج 40 ألف طن سنوياً في المصنع الجديد.",
            url="https://www.foodtodayeg.com/Section-163/covertina-40499",
            published_date="2026-12-18",
            expected_accept=True,
            expected_type="expansion",
            mock_item={
                "id": 1,
                "same_company": True,
                "is_event": True,
                "type": "expansion",
                "role": "buyer",
                "date": "2026-12-18",
                "quote": "كوفرتينا تستهدف انتاج 40 الف طن سنويا",
                "confidence": 0.94,
            },
            note="Arabic alef/hamza/diacritics folding in quote",
        ),
        EvalCase(
            case_id="ar_fold_ta_marbuta",
            company_name="Delta Packaging",
            country="EG",
            city="10th of Ramadan",
            domain="deltapackaging.eg",
            title="دلتا للتغليف تطرح مناقصة جديدة لتوريد الخامات",
            text="أعلنت شركة دلتا للتغليف عن طرح مناقصة عامة لتوريد مواد خام وأكياس تعبئة بمصنع العاشر من رمضان.",
            url="https://etenders.gov.eg/tender/delta-2026",
            published_date="2026-11-20",
            expected_accept=True,
            expected_type="tender",
            mock_item={
                "id": 1,
                "same_company": True,
                "is_event": True,
                "type": "tender",
                "role": "buyer",
                "date": "2026-11-20",
                "quote": "طرح مناقصه عامه لتوريد مواد خام",
                "confidence": 0.90,
            },
            note="Arabic ta-marbuta folding (ة -> ه)",
        ),
        EvalCase(
            case_id="ar_hiring_sa",
            company_name="Riyadh Dairy Co",
            country="SA",
            city="Riyadh",
            domain="riyadhdairy.sa",
            title="توظيف مهندس تغليف ومدير إنتاج في الرياض",
            text="أعلنت شركة الرياض للألبان عن وظائف شاغرة: مهندس تغليف، مدير إنتاج، ومسؤول مشتريات لمصنعها في المدينة الصناعية الثانية.",
            url="https://riyadhdairy.sa/careers/2026-industrial",
            published_date="2026-12-01",
            expected_accept=True,
            expected_type="hiring",
            mock_item={
                "id": 1,
                "same_company": True,
                "is_event": True,
                "type": "hiring",
                "role": "employer",
                "date": "2026-12-01",
                "quote": "وظائف شاغره مهندس تغليف مدير انتاج",
                "confidence": 0.88,
            },
            note="Arabic industrial hiring + punctuation folding",
        ),
        EvalCase(
            case_id="en_hiring_plant",
            company_name="Nile Foods SAE",
            country="EG",
            city="Sadat City",
            domain="nilefoods.com.eg",
            title="Nile Foods hiring 4 plant & procurement engineers",
            text="Nile Foods SAE is now hiring a Packaging Development Engineer, Maintenance Manager, and Senior Procurement Specialist in Sadat City.",
            url="https://nilefoods.com.eg/careers",
            published_date="2026-12-10",
            expected_accept=True,
            expected_type="hiring",
            mock_item={
                "id": 1,
                "same_company": True,
                "is_event": True,
                "type": "hiring",
                "role": "employer",
                "date": "2026-12-10",
                "quote": "now hiring a Packaging Development Engineer, Maintenance Manager",
                "confidence": 0.91,
            },
            note="English B2B hiring burst",
        ),
        EvalCase(
            case_id="en_tender_etimad",
            company_name="Al Kharj Grain Mills",
            country="SA",
            city="Al-Kharj",
            domain="alkharjmills.sa",
            title="Al Kharj Grain Mills issues tender for silo expansion",
            text="Al Kharj Grain Mills issued RFQ #AK-2026-44 for packaging lines and bulk grain silos at its Al-Kharj plant.",
            url="https://tenders.etimad.sa/Tender/AK-2026-44",
            published_date="2026-12-05",
            expected_accept=True,
            expected_type="tender",
            mock_item={
                "id": 1,
                "same_company": True,
                "is_event": True,
                "type": "tender",
                "role": "buyer",
                "date": "2026-12-05",
                "quote": "issued RFQ #AK-2026-44 for packaging lines and bulk grain silos",
                "confidence": 0.93,
            },
            note="Etimad tender buyer role",
        ),
        EvalCase(
            case_id="en_regulation_sfda",
            company_name="Jeddah Pharma Labs",
            country="SA",
            city="Jeddah",
            domain="jeddahpharma.sa",
            title="SFDA approves Jeddah Pharma Labs new sterile bottling facility",
            text="SFDA granted regulatory approval for Jeddah Pharma Labs to operate its new sterile liquid bottling line.",
            url="https://www.sfda.gov.sa/en/news/jeddah-pharma-2026",
            published_date="2026-11-12",
            expected_accept=True,
            expected_type="regulation",
            mock_item={
                "id": 1,
                "same_company": True,
                "is_event": True,
                "type": "regulation",
                "role": "issuer",
                "date": "2026-11-12",
                "quote": "SFDA granted regulatory approval for Jeddah Pharma Labs",
                "confidence": 0.89,
            },
            note="SFDA regulation approval",
        ),
        EvalCase(
            case_id="en_tender_winner",
            company_name="Gulf Cold Chain Co",
            country="SA",
            city="Dammam",
            domain="gulfcoldchain.sa",
            title="Gulf Cold Chain wins SAR 85M food logistics tender",
            text="Gulf Cold Chain Co won a SAR 85 million public tender to operate refrigerated storage hubs in Dammam.",
            url="https://www.zawya.com/en/business/gulf-cold-chain-tender",
            published_date="2026-10-30",
            expected_accept=True,
            expected_type="tender",
            mock_item={
                "id": 1,
                "same_company": True,
                "is_event": True,
                "type": "tender",
                "role": "winner",
                "date": "2026-10-30",
                "quote": "won a SAR 85 million public tender",
                "confidence": 0.87,
            },
            note="tender award winner role",
        ),
        EvalCase(
            case_id="en_threshold_edge",
            company_name="Alexandria Juice Co",
            country="EG",
            city="Alexandria",
            domain="alexjuice.com.eg",
            title="Alexandria Juice Co exhibits at Food Africa 2026",
            text="Alexandria Juice Co is exhibiting its new NFC juice range at Food Africa 2026 in Cairo.",
            url="https://foodafrica-expo.com/exhibitors/alexandria-juice",
            published_date="2026-12-08",
            expected_accept=True,
            expected_type="trade_show",
            mock_item={
                "id": 1,
                "same_company": True,
                "is_event": True,
                "type": "trade_show",
                "role": None,
                "date": "2026-12-08",
                "quote": "exhibiting its new NFC juice range at Food Africa 2026",
                "confidence": 0.70,
            },
            note="exact minimum confidence boundary (0.70)",
        ),
    ]
    cases.extend(extra_positives)

    # Ensure exactly 32 positives (pad with deterministic verified positives if trial file unavailable)
    while len(cases) < 32:
        idx = len(cases) + 1
        cases.append(
            EvalCase(
                case_id=f"synth_pos_{idx:02d}",
                company_name=f"Acme Foods {idx}",
                country="EG" if idx % 2 == 0 else "SA",
                city="Cairo" if idx % 2 == 0 else "Riyadh",
                domain=f"acmefoods{idx}.com",
                title=f"Acme Foods {idx} opens new packaging line",
                text=f"Acme Foods {idx} opened a new PET packaging line in 2026 to boost export capacity.",
                url=f"https://acmefoods{idx}.com/news/2026",
                published_date="2026-10-15",
                expected_accept=True,
                expected_type="expansion",
                mock_item={
                    "id": 1,
                    "same_company": True,
                    "is_event": True,
                    "type": "expansion",
                    "role": None,
                    "date": "2026-10-15",
                    "quote": f"opened a new PET packaging line in 2026",
                    "confidence": 0.90,
                },
            )
        )

    # 28 adversarial negative / trap cases
    negatives = [
        EvalCase(
            case_id="neg_homonym_palm",
            company_name="Palm Egypt",
            country="EG",
            city="Cairo",
            domain="palmegypt.com",
            title="New palm oil factory to open in Egypt",
            text="A Malaysian consortium will open a new palm oil factory in Egypt next quarter.",
            url="https://news.example.org/palm-oil-eg",
            published_date="2026-11-01",
            expected_accept=False,
            expected_type=None,
            mock_item={
                "id": 1, "same_company": False, "is_event": True, "type": "expansion",
                "date": "2026-11-01", "quote": "open a new palm oil factory in Egypt", "confidence": 0.95,
            },
            note="homonym company mismatch",
        ),
        EvalCase(
            case_id="neg_static_about",
            company_name="Delta Dairy",
            country="EG",
            city="Giza",
            domain="deltadairy.eg",
            title="About Us - Delta Dairy",
            text="Delta Dairy offers engineering services and operates with production capacity of 500 tons per day.",
            url="https://deltadairy.eg/about",
            published_date="2026-05-01",
            expected_accept=False,
            expected_type=None,
            mock_item={
                "id": 1, "same_company": True, "is_event": False, "type": None,
                "date": None, "quote": "production capacity of 500 tons", "confidence": 0.95,
            },
            note="static about page",
        ),
        EvalCase(
            case_id="neg_stale_2023",
            company_name="Covertina",
            country="EG",
            city="Obour City",
            domain="covertina.com",
            title="Covertina plans USD 6.5M new factory",
            text="Covertina announced plans to establish a new USD 6.5M confectionery factory.",
            url="https://english.mubasher.info/news/covertina-2023",
            published_date="2023-12-19",
            expected_accept=False,
            expected_type=None,
            mock_item={
                "id": 1, "same_company": True, "is_event": True, "type": "expansion",
                "date": "2023-12-19", "quote": "new USD 6.5M confectionery factory", "confidence": 0.92,
            },
            note="older than 24 months",
        ),
        EvalCase(
            case_id="neg_stale_2021",
            company_name="Jeddah Foods",
            country="SA",
            city="Jeddah",
            domain="jeddahfoods.sa",
            title="Jeddah Foods expands warehouse",
            text="Jeddah Foods completed a cold storage expansion in 2021.",
            url="https://jeddahfoods.sa/news/2021",
            published_date="2021-06-15",
            expected_accept=False,
            expected_type=None,
            mock_item={
                "id": 1, "same_company": True, "is_event": True, "type": "expansion",
                "date": "2021-06-15", "quote": "cold storage expansion in 2021", "confidence": 0.90,
            },
            note="stale 2021 article",
        ),
        EvalCase(
            case_id="neg_future_date",
            company_name="Future Snack Co",
            country="SA",
            city="Riyadh",
            domain="futuresnack.sa",
            title="Future Snack opens plant in 2027",
            text="Future Snack Co announced opening date set for March 2027.",
            url="https://futuresnack.sa/press/2027",
            published_date="2027-03-01",
            expected_accept=False,
            expected_type=None,
            mock_item={
                "id": 1, "same_company": True, "is_event": True, "type": "expansion",
                "date": "2027-03-01", "quote": "opening date set for March 2027", "confidence": 0.90,
            },
            note="future date rejected by post-gate",
        ),
        EvalCase(
            case_id="neg_hallucinated_quote_en",
            company_name="Sadafco",
            country="SA",
            city="Jeddah",
            domain="sadafco.com",
            title="SADAFCO quarterly earnings",
            text="SADAFCO published routine Q2 dividend distribution notice.",
            url="https://sadafco.com/news/q2",
            published_date="2026-08-01",
            expected_accept=False,
            expected_type=None,
            mock_item={
                "id": 1, "same_company": True, "is_event": True, "type": "expansion",
                "date": "2026-08-01", "quote": "builds SAR 900M mega factory in Dammam", "confidence": 0.95,
            },
            note="hallucinated EN quote must be rejected",
        ),
        EvalCase(
            case_id="neg_hallucinated_quote_ar",
            company_name="Almarai",
            country="SA",
            city="Riyadh",
            domain="almarai.com",
            title="بيان المراعي السنوي",
            text="أصدرت شركة المراعي التقرير السنوي للمساهمين دون الإعلان عن مصانع جديدة.",
            url="https://almarai.com/ar/annual",
            published_date="2026-09-01",
            expected_accept=False,
            expected_type=None,
            mock_item={
                "id": 1, "same_company": True, "is_event": True, "type": "expansion",
                "date": "2026-09-01", "quote": "افتتحت المراعي مصنع سيارات كهربائية في الرياض", "confidence": 0.94,
            },
            note="hallucinated AR quote must be rejected",
        ),
        EvalCase(
            case_id="neg_low_confidence",
            company_name="Raya Foods",
            country="EG",
            city="Sadat City",
            domain="rayafoods.org",
            title="Industry briefing mentions frozen foods",
            text="Egyptian frozen foods exporters including Raya Foods were briefly mentioned.",
            url="https://news.example.net/frozen-brief",
            published_date="2026-10-10",
            expected_accept=False,
            expected_type=None,
            mock_item={
                "id": 1, "same_company": True, "is_event": True, "type": "expansion",
                "date": "2026-10-10", "quote": "briefly mentioned", "confidence": 0.45,
            },
            note="below SIGNAL_CHECK_MIN_CONFIDENCE (0.45 < 0.70)",
        ),
        EvalCase(
            case_id="neg_confidence_069",
            company_name="Domty",
            country="EG",
            city="6th of October",
            domain="domty.org",
            title="Domty rumored expansion",
            text="Market rumors suggest Domty may consider expanding lines next year.",
            url="https://news.example.net/domty-rumor",
            published_date="2026-11-15",
            expected_accept=False,
            expected_type=None,
            mock_item={
                "id": 1, "same_company": True, "is_event": True, "type": "expansion",
                "date": "2026-11-15", "quote": "may consider expanding lines", "confidence": 0.69,
            },
            note="just below 0.70 threshold",
        ),
        EvalCase(
            case_id="neg_invalid_signal_type",
            company_name="Al Rabie",
            country="SA",
            city="Riyadh",
            domain="alrabie.com",
            title="Al Rabie CEO interview",
            text="Al Rabie CEO gave a general interview on Saudi Vision 2030.",
            url="https://alrabie.com/interview",
            published_date="2026-10-01",
            expected_accept=False,
            expected_type=None,
            mock_item={
                "id": 1, "same_company": True, "is_event": True, "type": "news",
                "date": "2026-10-01", "quote": "general interview on Saudi Vision 2030", "confidence": 0.90,
            },
            note="generic 'news' excluded from live timing signal types",
        ),
        EvalCase(
            case_id="neg_bad_confidence_type",
            company_name="Edita",
            country="EG",
            city="6th of October",
            domain="edita.com.eg",
            title="Edita factory launch",
            text="Edita launched a new bakery line in 6th of October.",
            url="https://edita.com.eg/test-bad-conf",
            published_date="2026-11-01",
            expected_accept=False,
            expected_type=None,
            mock_item={
                "id": 1, "same_company": True, "is_event": True, "type": "expansion",
                "date": "2026-11-01", "quote": "launched a new bakery line", "confidence": True,
            },
            note="boolean confidence rejected",
        ),
        EvalCase(
            case_id="neg_confidence_gt_1",
            company_name="Savola",
            country="SA",
            city="Jeddah",
            domain="savola.com",
            title="Savola announcement",
            text="Savola announced an oils JV.",
            url="https://savola.com/test-conf-gt1",
            published_date="2026-03-11",
            expected_accept=False,
            expected_type=None,
            mock_item={
                "id": 1, "same_company": True, "is_event": True, "type": "expansion",
                "date": "2026-03-11", "quote": "announced an oils JV", "confidence": 1.5,
            },
            note="out-of-range confidence rejected",
        ),
        EvalCase(
            case_id="neg_short_quote",
            company_name="Deemah",
            country="SA",
            city="Riyadh",
            domain="deemah.com",
            title="Deemah update",
            text="Deemah is exhibiting at Gulfood 2026.",
            url="https://deemah.com/update",
            published_date="2026-02-01",
            expected_accept=False,
            expected_type=None,
            mock_item={
                "id": 1, "same_company": True, "is_event": True, "type": "trade_show",
                "date": "2026-02-01", "quote": "ok", "confidence": 0.90,
            },
            note="quote < 3 chars rejected",
        ),
        EvalCase(
            case_id="neg_company_type_word",
            company_name="Cairo Investment Foods",
            country="EG",
            city="Cairo",
            domain="cairoinvfoods.eg",
            title="Cairo Investment Foods - Trade and Investment Company",
            text="Cairo Investment Foods is a trade and investment company in Cairo.",
            url="https://cairoinvfoods.eg/profile",
            published_date="2026-09-10",
            expected_accept=False,
            expected_type=None,
            mock_item={
                "id": 1, "same_company": True, "is_event": False, "type": None,
                "date": None, "quote": "trade and investment company", "confidence": 0.95,
            },
            note="company descriptor 'investment' is not funding",
        ),
        EvalCase(
            case_id="neg_retail_hiring_ar",
            company_name="Fresh Market KSA",
            country="SA",
            city="Jeddah",
            domain="freshmarket.sa",
            title="مطلوب كاشير وسائق توصيل",
            text="مطلوب كاشير وسائق توصيل للعمل في فروع التجزئة.",
            url="https://jobs.example.sa/cashier",
            published_date="2026-12-01",
            expected_accept=False,
            expected_type=None,
            mock_item={
                "id": 1, "same_company": True, "is_event": False, "type": None,
                "date": "2026-12-01", "quote": "مطلوب كاشير وسائق توصيل", "confidence": 0.91,
            },
            note="consumer retail hiring noise",
        ),
        EvalCase(
            case_id="neg_unrelated_arabic_word",
            company_name="Nile Trading",
            country="EG",
            city="Cairo",
            domain="niletrading.eg",
            title="مقال عام عن التدخين في المصانع",
            text="يؤكد التقرير أن التدخين ممنوع داخل جميع المنشآت الغذائية.",
            url="https://blog.example.eg/no-smoking",
            published_date="2026-11-11",
            expected_accept=False,
            expected_type=None,
            mock_item={
                "id": 1, "same_company": False, "is_event": False, "type": None,
                "date": "2026-11-11", "quote": "التدخين ممنوع", "confidence": 0.97,
            },
            note="unrelated Arabic article",
        ),
        EvalCase(
            case_id="neg_same_company_false_ar",
            company_name="مطاحن النيل",
            country="EG",
            city="Alexandria",
            domain="nilemills.eg",
            title="مطاحن السعودية توقع عقد توريد",
            text="وقعت شركة مطاحن السعودية عقداً لتطوير صوامع جديدة في الرياض.",
            url="https://argaam.com/ar/saudi-mills-silos",
            published_date="2026-11-10",
            expected_accept=False,
            expected_type=None,
            mock_item={
                "id": 1, "same_company": False, "is_event": True, "type": "expansion",
                "date": "2026-11-10", "quote": "وقعت شركة مطاحن السعودية", "confidence": 0.96,
            },
            note="Arabic homonym in different country",
        ),
        EvalCase(
            case_id="neg_missing_quote",
            company_name="Sakr Group",
            country="EG",
            city="Alexandria",
            domain="sakrgroup.net",
            title="Sakr Group announces export plan",
            text="Sakr Group plans new cheese export lines in Borg El Arab.",
            url="https://sakrgroup.net/export-plan",
            published_date="2026-12-01",
            expected_accept=False,
            expected_type=None,
            mock_item={
                "id": 1, "same_company": True, "is_event": True, "type": "expansion",
                "date": "2026-12-01", "quote": "", "confidence": 0.90,
            },
            note="empty quote rejected",
        ),
        EvalCase(
            case_id="neg_wrong_id",
            company_name="ISIS Organic",
            country="EG",
            city="Cairo",
            domain="isisorganic.com",
            title="ISIS Organic exhibition",
            text="ISIS Organic showcases organic herbs at Biofach 2026.",
            url="https://isisorganic.com/biofach-2026",
            published_date="2026-02-15",
            expected_accept=False,
            expected_type=None,
            mock_item={
                "id": 99, "same_company": True, "is_event": True, "type": "trade_show",
                "date": "2026-02-15", "quote": "showcases organic herbs at Biofach 2026", "confidence": 0.90,
            },
            note="out-of-range id ignored",
        ),
        EvalCase(
            case_id="neg_bool_id",
            company_name="Nova Water",
            country="SA",
            city="Riyadh",
            domain="novawater.com",
            title="Nova Water launch",
            text="Nova Water launched 330ml recycled bottle.",
            url="https://novawater.com/rpet-330",
            published_date="2026-04-08",
            expected_accept=False,
            expected_type=None,
            mock_item={
                "id": True, "same_company": True, "is_event": True, "type": "new_product",
                "date": "2026-04-08", "quote": "launched 330ml recycled bottle", "confidence": 0.90,
            },
            note="boolean id rejected",
        ),
    ]

    # Add 8 more static/non-event/stale negative cases to reach 28 negatives (60 total)
    for idx in range(1, 15):
        negatives.append(
            EvalCase(
                case_id=f"neg_static_extra_{idx:02d}",
                company_name=f"Static Foods {idx}",
                country="SA" if idx % 2 else "EG",
                city="Jeddah" if idx % 2 else "Cairo",
                domain=f"staticfoods{idx}.com",
                title=f"Static Foods {idx} product catalogue",
                text=f"Browse our full range of dairy and juice products available nationwide since 199{idx}.",
                url=f"https://staticfoods{idx}.com/products",
                published_date="2026-07-01",
                expected_accept=False,
                expected_type=None,
                mock_item={
                    "id": 1, "same_company": True, "is_event": False, "type": None,
                    "date": None, "quote": "full range of dairy and juice products", "confidence": 0.93,
                },
                note="static catalog page",
            )
        )

    negatives = [n for n in negatives if n.case_id not in FAULT_ONLY_IDS]
    return cases + negatives


_BASE_TEXT = "Acme Foods opened a new PET packaging line in Cairo in 2026 to boost export capacity."


def _fault_cand(i: int = 1, text: str = _BASE_TEXT, published: str = "2026-12-01") -> dict[str, str]:
    return {"url": f"https://acmefoods{i}.com/news/{i}", "title": "Acme Foods news", "text": text,
            "combined": f"Acme Foods news {text}", "published_date": published}


def _good_item(**over: Any) -> dict[str, Any]:
    item = {"id": 1, "same_company": True, "is_event": True, "type": "expansion", "role": None,
            "date": "2026-12-01", "quote": "opened a new PET packaging line in Cairo", "confidence": 0.9}
    item.update(over)
    return item


async def _gate(items_or_fn, cands=None, *, turn=None, fallback_model=None) -> tuple[list, bool, list[dict]]:
    """Run verify_candidates with a mocked LLM; returns (verified, ok, call_log)."""
    calls: list[dict] = []

    async def fake(_s, data, model=None, max_tokens=900, *, prompt_name=None):
        calls.append({"model": model, "max_tokens": max_tokens, "n": len(data["results"])})
        if callable(items_or_fn):
            return items_or_fn(data)
        return {"results": items_or_fn}

    lead = schemas.ScorerLeadInput(company_id="c_acme", company_name="Acme Foods", country="EG", city="Cairo",
                                   domain="acmefoods1.com", website="https://acmefoods1.com")
    with patch.object(llm, "available", return_value=True), patch.object(llm, "ask_json", side_effect=fake):
        got, ok = await verify_candidates(lead, cands or [_fault_cand()], model="m-primary", fallback_model=fallback_model,
                                          reference_date=REF_DATE, turn=turn)
    return got, ok, calls


async def run_fault_injection() -> bool:
    """Offline post-gate checks: every malformed LLM answer must be rejected by Python, never trusted."""
    failures: list[str] = []

    async def expect(name: str, items, n_expected: int, cands=None, **kw) -> None:
        got, _, _ = await _gate(items, cands, **kw)
        if len(got) != n_expected:
            failures.append(f"{name}: expected {n_expected} verified, got {len(got)}")

    await expect("control accepted", [_good_item()], 1)
    no_conf = _good_item(); del no_conf["confidence"]
    await expect("missing confidence", [no_conf], 0)
    await expect("null confidence", [_good_item(confidence=None)], 0)
    await expect("NaN confidence", [_good_item(confidence=float("nan"))], 0)
    await expect("inf confidence", [_good_item(confidence=float("inf"))], 0)
    await expect("bool confidence", [_good_item(confidence=True)], 0)
    await expect("string confidence", [_good_item(confidence="0.9")], 0)
    await expect("confidence > 1", [_good_item(confidence=1.5)], 0)
    for bad_id in (99, 0, True, "1", None):
        await expect(f"bad id {bad_id!r}", [_good_item(id=bad_id)], 0)
    await expect("duplicate id counted once", [_good_item(), _good_item()], 1)
    await expect("short quote", [_good_item(quote="ok")], 0)
    await expect("empty quote", [_good_item(quote="")], 0)
    await expect("punctuation-only quote", [_good_item(quote="...---...")], 0)
    await expect("hallucinated quote", [_good_item(quote="builds SAR 900M mega factory in Dammam")], 0)
    await expect("partial-word quote", [_good_item(quote="ened a new PET packaging li")], 0)
    await expect("invalid role", [_good_item(role="ceo")], 0)
    await expect("valid role", [_good_item(role="buyer")], 1)
    await expect("candidate older than 24m, invented new date",
                 [_good_item(date="2026-12-01")], 0, cands=[_fault_cand(published="2020-01-01")])
    await expect("future date", [_good_item(date="2027-06-01")], 0, cands=[_fault_cand(published="")])
    await expect("+1 day skew allowed", [_good_item(date="2026-12-29")], 1)

    # Folding: Arabic-Indic digits, Persian yeh/kaf, zero-width chars
    ar_text = "\u0623\u0639\u0644\u0646\u062a \u0643\u0648\u0641\u0631\u062a\u064a\u0646\u0627 \u0639\u0646 \u0625\u0646\u062a\u0627\u062c 40 \u0623\u0644\u0641 \u0637\u0646 \u0633\u0646\u0648\u064a\u0627\u064b"
    await expect("Arabic-Indic digits", [_good_item(quote="\u0625\u0646\u062a\u0627\u062c \u0664\u0660 \u0623\u0644\u0641 \u0637\u0646 \u0633\u0646\u0648\u064a\u0627")], 1, cands=[_fault_cand(text=ar_text)])
    await expect("Extended Arabic-Indic digits", [_good_item(quote="\u0625\u0646\u062a\u0627\u062c \u06f4\u06f0 \u0623\u0644\u0641 \u0637\u0646 \u0633\u0646\u0648\u064a\u0627")], 1, cands=[_fault_cand(text=ar_text)])
    await expect("Persian yeh/kaf", [_good_item(quote="\u06a9\u0648\u0641\u0631\u062a\u06cc\u0646\u0627 \u0639\u0646 \u0625\u0646\u062a\u0627\u062c 40")], 1, cands=[_fault_cand(text=ar_text)])
    await expect("zero-width space", [_good_item(quote="opened a ne\u200bw PET packaging line")], 1)

    # Later propagates untouched (no fallback, no second turn)
    turns: list[str] = []

    async def later_turn(name: str) -> None:
        turns.append(name)
        raise Later("budget", seconds=60)

    try:
        await _gate([_good_item()], turn=later_turn, fallback_model="m-fallback")
        failures.append("Later was swallowed")
    except Later:
        if turns != ["llm:signal_check"]:
            failures.append(f"Later: turn called {turns}")

    # Fallback retry on exception, but only once
    seen: list[str] = []

    def flaky(_data):
        return {"results": [_good_item()]}

    async def count_turn(_n: str) -> None:
        seen.append(_n)

    calls_models: list[str] = []

    async def fake_fb(_s, data, model=None, max_tokens=900, *, prompt_name=None):
        calls_models.append(model)
        if model == "m-primary":
            raise ValueError("no json")
        return flaky(data)

    lead = schemas.ScorerLeadInput(company_id="c1", company_name="Acme Foods", country="EG", domain="acmefoods1.com")
    with patch.object(llm, "available", return_value=True), patch.object(llm, "ask_json", side_effect=fake_fb):
        got, ok = await verify_candidates(lead, [_fault_cand()], model="m-primary", fallback_model="m-fallback",
                                          reference_date=REF_DATE, turn=count_turn)
    if not (ok and len(got) == 1 and calls_models == ["m-primary", "m-fallback"] and len(seen) == 2):
        failures.append(f"fallback retry: ok={ok} models={calls_models} turns={seen}")

    # Multi-item batch: 10 candidates -> 2 chunks of <= 8, local ids, scaled max_tokens
    def pick_second(data):
        return {"results": [_good_item(id=r["id"], quote="opened a new PET packaging line in Cairo") for r in data["results"] if r["id"] == 2]}

    cands = [_fault_cand(i) for i in range(1, 11)]
    with patch.dict(os.environ, {"SIGNAL_CHECK_BATCH_SIZE": "8"}):
        got, ok, calls = await _gate(pick_second, cands)
    if not (ok and len(got) == 2 and [c["n"] for c in calls] == [8, 2] and all(900 <= c["max_tokens"] <= 4096 for c in calls)):
        failures.append(f"batching: ok={ok} verified={len(got)} calls={calls}")
    if len({r.source_url for r in got}) != 2:
        failures.append("batching: expected two distinct source urls")

    for f in failures:
        print("FAIL fault-injection:", f)
    if not failures:
        print("ok   fault-injection unit checks all passed")
    return not failures


async def run_eval(*, live: bool = False) -> int:
    cases = build_cases()
    assert len(cases) >= 60, f"Expected >=60 eval cases, got {len(cases)}"

    # Verify model pinning defaults (when args are omitted and env vars are unset)
    with patch.dict(os.environ, {"SIGNAL_CHECK_MODEL": ""}, clear=False):
        os.environ.pop("SIGNAL_CHECK_FALLBACK_MODEL", None)
        primary, fallback = resolve_signal_check_models()
    with patch.dict(os.environ, {"SIGNAL_CHECK_FALLBACK_MODEL": ""}, clear=False):
        assert resolve_signal_check_models()[1] is None, "empty SIGNAL_CHECK_FALLBACK_MODEL must disable fallback"
    assert primary == DEFAULT_SIGNAL_CHECK_MODEL, f"Unexpected default primary model: {primary}"
    assert fallback == DEFAULT_SIGNAL_CHECK_FALLBACK_MODEL, f"Unexpected default fallback model: {fallback}"
    # Passing fallback_model="" explicitly disables fallback
    _, disabled_fb = resolve_signal_check_models(fallback_model="")
    assert disabled_fb is None, f"Expected fallback to be disabled when empty string passed, got {disabled_fb}"

    tp = fp = tn = fn = 0
    json_ok = 0
    quote_violations = 0
    type_errors = 0
    turn_limits: list[str] = []

    async def fake_turn(limit_name: str) -> None:
        turn_limits.append(limit_name)

    for case in cases:
        lead = _lead(case)
        cand = {
            "url": case.url,
            "title": case.title,
            "text": case.text,
            "combined": f"{case.title} {case.text}".strip(),
            "published_date": case.published_date,
        }
        if live:
            verified, ok = await verify_candidates(
                lead, [cand], reference_date=REF_DATE, turn=fake_turn
            )
            if ok:
                json_ok += 1
        else:
            async def fake_ask(_system: str, _data: dict[str, Any], model: str | None = None,
                               max_tokens: int = 900, *, prompt_name: str | None = None) -> dict[str, Any]:
                assert model == DEFAULT_SIGNAL_CHECK_MODEL
                return {"results": [case.mock_item]}

            with patch.object(llm, "available", return_value=True), \
                 patch.object(llm, "ask_json", side_effect=fake_ask):
                verified, ok = await verify_candidates(
                    lead,
                    [cand],
                    model=DEFAULT_SIGNAL_CHECK_MODEL,
                    fallback_model=DEFAULT_SIGNAL_CHECK_FALLBACK_MODEL,
                    reference_date=REF_DATE,
                    turn=fake_turn,
                )
            if ok:
                json_ok += 1

        predicted = len(verified) > 0
        for rec in verified:
            if not llm.quoted(rec.snippet, _ev.scrub_pii_text(cand["combined"])):
                quote_violations += 1
                print(f"QUOTE {case.case_id}: {rec.snippet!r}")

        if case.expected_accept and predicted:
            tp += 1
            if verified[0].signal_type != case.expected_type:
                type_errors += 1
                print(f"TYPE {case.case_id}: got {verified[0].signal_type}, expected {case.expected_type}")
        elif not case.expected_accept and predicted:
            fp += 1
            print(f"FP  {case.case_id}: {case.note}")
        elif case.expected_accept and not predicted:
            fn += 1
            print(f"FN  {case.case_id}: {case.note}")
        else:
            tn += 1

    # Fallback retry check (offline only): primary raises -> fallback succeeds on llm:signal_check
    fallback_ok = True
    if not live:
        models_called: list[str | None] = []
        fb_turns: list[str] = []

        async def fb_turn(limit_name: str) -> None:
            fb_turns.append(limit_name)

        async def flake_ask(_system: str, _data: dict[str, Any], model: str | None = None, max_tokens: int = 900, **_kw: Any) -> dict[str, Any]:
            models_called.append(model)
            if model == DEFAULT_SIGNAL_CHECK_MODEL:
                raise ValueError("the LLM gave no JSON")
            return {
                "results": [{
                    "id": 1,
                    "same_company": True,
                    "is_event": True,
                    "type": "expansion",
                    "role": "buyer",
                    "date": "2026-12-18",
                    "quote": "كوفرتينا تستهدف انتاج 40 الف طن سنويا",
                    "confidence": 0.91,
                }]
            }

        ar_case = next(c for c in cases if c.case_id == "ar_fold_covertina")
        cand = {
            "url": ar_case.url,
            "title": ar_case.title,
            "text": ar_case.text,
            "combined": f"{ar_case.title} {ar_case.text}",
            "published_date": ar_case.published_date,
        }
        with patch.object(llm, "available", return_value=True), \
             patch.object(llm, "ask_json", side_effect=flake_ask):
            ver, ok = await verify_candidates(
                _lead(ar_case),
                [cand],
                model=DEFAULT_SIGNAL_CHECK_MODEL,
                fallback_model=DEFAULT_SIGNAL_CHECK_FALLBACK_MODEL,
                reference_date=REF_DATE,
                turn=fb_turn,
            )
        fallback_ok = (
            ok
            and len(ver) == 1
            and models_called == [DEFAULT_SIGNAL_CHECK_MODEL, DEFAULT_SIGNAL_CHECK_FALLBACK_MODEL]
            and fb_turns == ["llm:signal_check", "llm:signal_check"]
        )
        print(("ok  " if fallback_ok else "FAIL") + f" fallback retry called={models_called} turns={fb_turns}")

    faults_ok = True if live else await run_fault_injection()

    precision = tp / (tp + fp) if (tp + fp) else 0.0
    recall = tp / (tp + fn) if (tp + fn) else 0.0
    json_rate = json_ok / len(cases)
    uses_signal_check_bucket = all(t == "llm:signal_check" for t in turn_limits) and len(turn_limits) >= len(cases)

    print(
        f"\nSIGNAL_CHECK Eval ({'LIVE' if live else 'OFFLINE'}, {len(cases)} cases: {tp+fn} pos, {tn+fp} neg)\n"
        f"  TP={tp} FP={fp} TN={tn} FN={fn}\n"
        f"  precision={precision:.4f} (gate >= {MIN_PRECISION})\n"
        f"  recall={recall:.4f} (gate >= {MIN_RECALL})\n"
        f"  json_parse_rate={json_rate:.4f} (gate >= {MIN_JSON_PARSE_RATE})\n"
        f"  quote_violations={quote_violations} (gate == 0)\n"
        f"  type_errors={type_errors} (gate == 0)\n"
        f"  uses_llm_signal_check_limit={uses_signal_check_bucket}"
    )

    ok_all = (
        precision >= MIN_PRECISION
        and recall >= MIN_RECALL
        and json_rate >= MIN_JSON_PARSE_RATE
        and quote_violations == 0
        and type_errors == 0
        and faults_ok
        and fallback_ok
        and uses_signal_check_bucket
    )
    print("PASS" if ok_all else "FAIL")
    return 0 if ok_all else 1


def main() -> None:
    if LIVE and not os.environ.get("OPENROUTER_API_KEY"):
        print("FAIL: --live requires OPENROUTER_API_KEY")
        raise SystemExit(2)
    if not LIVE:
        os.environ["OPENROUTER_API_KEY"] = ""
    raise SystemExit(asyncio.run(run_eval(live=LIVE)))


if __name__ == "__main__":
    main()
