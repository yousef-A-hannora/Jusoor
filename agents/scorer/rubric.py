"""Translates a client `CompanyProfile` into an auditable `NeedRubric` (LLM + offline)."""

from __future__ import annotations

import json
import logging
import os
import re
from typing import Any

from dotenv import load_dotenv
from shared.tracing import AsyncOpenAI, trace_metadata
from shared.prompts import get_prompt

from agents.scorer.evidence import fold_text, has_arabic, tokenize
from agents.scorer.prompts import RUBRIC_PROMPT
from agents.scorer.schemas import NeedRubric, OutputLanguage, ScaleTier
from shared.schemas.output_schemas import CompanyProfile

load_dotenv()
logger = logging.getLogger("jusoor.scorer.rubric")

_GENERIC_TOKENS = frozenset({
    "and", "the", "for", "with", "from", "that", "this", "into", "their", "our",
    "company", "companies", "business", "businesses", "solutions", "solution",
    "services", "service", "products", "product", "industry", "industrial",
    "sector", "sectors", "manufacturers", "manufacturer", "high", "quality",
    "custom", "customized", "serving", "design", "manufacture", "specialized",
    "multiple", "sizes", "including", "such", "etc", "new", "other", "general",
    "global", "international", "local", "leading", "provider", "supplier",
    "شركة", "مصنع", "صناعة", "خدمات", "منتجات", "حلول", "عامة", "جودة", "عالية",
})

# Domain-level need expansion across 10 core MENA B2B verticals (English + Arabic):
# (supplier_offering_triggers, downstream_buyer_indicators, competitor_or_in_house_phrases)
_NEED_EXPANSION_RULES: list[tuple[tuple[str, ...], list[str], list[str]]] = [
    (
        ("bottle", "bottles", "tube", "tubes", "sleeve", "sleeves", "packaging", "plastic", "عبوات", "زجاجات", "تغليف", "بلاستيك"),
        [
            "syrup", "syrups", "suspension", "liquid", "liquids", "shampoo", "lotion",
            "cream", "creams", "gel", "sauce", "sauces", "juice", "juices", "dairy",
            "milk", "beverage", "beverages", "oil", "oils", "detergent", "detergents",
            "soap", "cosmetic", "cosmetics", "skincare", "perfume", "pharmaceutical",
            "pharma", "medicine", "paint", "paints", "coatings", "chemical", "chemicals",
            "food", "cleaning", "disinfectant", "drops", "ampoule", "serum", "paste",
            "دواء", "ادويه", "مستحضرات", "تجميل", "اغذيه", "البان", "عصير", "عصائر",
            "منظفات", "صابون", "شامبو", "كريم", "دهانات", "كيماويات", "شراب", "زيوت",
            "صلصه", "مشروبات", "معقمات", "عطور",
        ],
        [
            "blow molding", "injection molding", "extrusion", "plastic packaging manufacturer",
            "makes own bottles", "in-house packaging", "packaging plant", "packaging factory",
            "تصنيع عبوات", "مصنع تغليف", "خطوط نفخ البلاستيك",
        ],
    ),
    (
        ("pallet", "pallets", "timber", "wood", "plywood", "خشب", "طبال", "باليت"),
        [
            "warehouse", "warehousing", "export", "exporter", "logistics", "shipping",
            "freight", "factory", "manufacturing", "furniture", "contracting", "fmcg",
            "building materials", "ceramics", "cement", "agricultural",
            "تصدير", "مستودعات", "شحن", "لوجستيات", "اثاث", "مصنع", "سيراميك", "مواد بناء",
        ],
        ["sawmill", "makes own pallets", "pallet manufacturer", "timber trader", "مصنع بالتات", "تجاره اخشاب"],
    ),
    (
        ("detergent", "detergents", "cleaning", "disinfectant", "hygiene", "منظفات", "معقمات"),
        [
            "hotel", "hotels", "hospital", "hospitals", "clinic", "mall", "facility",
            "catering", "laundry", "food processing", "restaurant", "cleaning company",
            "resort", "airport", "school", "university",
            "فندق", "فنادق", "مستشفي", "مستشفيات", "تنظيف", "مغسله", "مطاعم", "منتجع", "مرافق",
        ],
        ["in-house chemical mixing", "makes own detergents", "detergents factory", "تصنيع منظفات", "مصنع منظفات"],
    ),
    (
        ("cable", "cables", "transformer", "switchgear", "electrical", "solar", "كابلات", "محولات", "كهرباء"),
        [
            "construction", "contractor", "substation", "power plant", "solar", "utilities",
            "real estate", "developer", "infrastructure", "oil", "gas", "industrial project",
            "epc", "electromechanical", "mep",
            "مقاولات", "طاقه", "محطات", "تطوير عقاري", "بنيه تحتيه", "كهروميكانيك",
        ],
        ["cable manufacturer", "makes own cables", "transformer factory", "مصنع كابلات", "تصنيع محولات"],
    ),
    (
        ("software", "erp", "saas", "mobile app", "cloud", "outsourcing", "برمجيات", "تطبيقات", "انظمه"),
        [
            "retail chain", "logistics", "hospital", "healthcare", "bank", "fintech",
            "manufacturing", "distributor", "e-commerce", "ecommerce", "real estate",
            "education", "enterprise", "chain", "branches",
            "مستشفيات", "تجزئه", "لوجستيات", "بنوك", "تمويل", "تجاره الكترونيه", "توزيع",
        ],
        ["software house", "software development company", "it outsourcing", "in-house software team", "شركه برمجيات", "تطوير برمجيات"],
    ),
    (
        ("steel", "rebar", "metal", "aluminum", "aluminium", "iron", "sheets", "حديد", "صلب", "الومنيوم", "معادن"),
        [
            "construction", "contracting", "contractor", "real estate", "developer",
            "fabrication", "machinery", "automotive", "shipbuilding", "infrastructure", "bridge",
            "مقاولات", "انشاءات", "تطوير عقاري", "تشكيل معادن", "هياكل معدنيه",
        ],
        ["steel mill", "steel trader", "rebar manufacturer", "aluminum extrusion plant", "مصنع حديد", "تجاره حديد"],
    ),
    (
        ("printing", "carton", "cartons", "corrugated", "label", "labels", "paper", "طباعه", "كرتون", "ملصقات", "ورق"),
        [
            "food", "beverage", "pharma", "pharmaceutical", "cosmetics", "fmcg",
            "e-commerce", "apparel", "garments", "publishing", "agriculture", "exporter",
            "اغذيه", "ادويه", "مستحضرات", "ملابس", "تصدير", "نشر",
        ],
        ["printing press", "corrugated box factory", "in-house printing", "مطبعه", "مصنع كرتون"],
    ),
    (
        ("hvac", "refrigeration", "chiller", "cooling", "cold room", "machinery", "تكييف", "تبريد", "معدات صناعيه"),
        [
            "cold storage", "food processing", "dairy", "meat", "poultry", "supermarket chain",
            "warehouse", "hospital", "mall", "hotel", "pharmaceutical", "logistics",
            "تبريد", "تجميد", "مجازر", "البان", "مستودعات", "مستشفيات", "فنادق", "مولات",
        ],
        ["hvac manufacturer", "refrigeration manufacturer", "chiller factory", "مصنع تكييف", "تصنيع غرف تبريد"],
    ),
    (
        ("freight", "logistics", "customs clearance", "shipping", "3pl", "شحن", "تخليص جمركي", "لوجستيات"),
        [
            "importer", "exporter", "manufacturing", "trading", "distributor",
            "e-commerce", "automotive", "machinery", "retail", "wholesale",
            "استيراد", "تصدير", "توزيع", "مصنع", "تجاره",
        ],
        ["freight forwarder", "shipping line", "customs broker", "own fleet", "شركه شحن", "تخليص جمركي"],
    ),
    (
        ("polymer", "polymers", "resin", "resins", "solvent", "raw chemical", "pigment", "بوليمر", "راتنجات", "مذيبات"),
        [
            "plastics", "paint", "paints", "coatings", "adhesives", "textiles",
            "detergents", "rubber", "pipes", "water treatment", "fertilizer",
            "بلاستيك", "دهانات", "منسوجات", "مواسير", "معالجه مياه", "اسمده", "مطاط",
        ],
        ["petrochemical producer", "polymer manufacturer", "resin plant", "مصنع بتروكيماويات", "تصنيع بوليمرات"],
    ),
]

_DEFAULT_NON_B2B_INDICATORS = [
    "dental clinic", "dentistry", "beauty salon", "hair salon", "barber", "spa",
    "pet shop", "vet clinic", "cafe", "coffee shop", "bakery", "supermarket",
    "grocery", "pharmacy", "retail store", "boutique", "gym", "outpatient",
    "عياده اسنان", "صالون تجميل", "كافيه", "سوبر ماركت", "صيدليه", "مقهى", "حلاق",
]

_DEFAULT_RESELLER_INDICATORS = [
    "reseller only", "broker", "wholesale distributor only", "retail only",
    "trading shop", "import export only", "موزع فقط", "تجاره تجزئه فقط",
]

_DEFAULT_IN_HOUSE_INDICATORS = [
    "in-house", "vertically integrated", "own packaging plant", "own factory for",
    "manufactures its own", "produces its own", "self-supplied",
    "تصنيع ذاتي", "خطوط انتاج خاصه به",
]


def _detect_output_language(profile: CompanyProfile) -> OutputLanguage:
    if any(lang.strip().lower().startswith("ar") for lang in profile.languages):
        # If English is not also listed, prefer Arabic.
        if not any(lang.strip().lower().startswith("en") for lang in profile.languages):
            return "ar"
    if has_arabic(profile.company_name) or has_arabic(profile.primary_domain):
        return "ar"
    return "en"


def _infer_scale_tier(profile: CompanyProfile) -> ScaleTier:
    blob = fold_text(" ".join(profile.size_signals))
    if any(
        marker in blob
        for marker in (
            "billion", "1b", "500+", "1000+", "24/7", "24 7", "10 000", "10000",
            "30+ countries", "iso 7", "multinational", "enterprise", "publicly listed",
        )
    ):
        return "enterprise"
    if any(
        marker in blob
        for marker in ("100+", "200+", "iso", "export", "regional", "branches", "multiple lines")
    ):
        return "mid_market"
    return "sme"


def _strip_json_fences(raw: str) -> str:
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _dedup_preserve(items: list[str], limit: int = 80) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        cleaned = str(item).strip()
        key = fold_text(cleaned)
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(cleaned)
        if len(out) >= limit:
            break
    return out


class RubricBuilder:
    """Builds a `NeedRubric` from a `CompanyProfile` via LLM or deterministic rules."""

    def __init__(self, model: str | None = None, api_key: str | None = None):
        self.model = model or os.getenv("SCORER_MODEL") or os.getenv("LEADS_MODEL") or "openrouter/free"
        self.api_key = api_key if api_key is not None else os.getenv("OPENROUTER_API_KEY", "")
        self._client: AsyncOpenAI | None = None
        self.last_usage: dict[str, int] = {
            "calls": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
        }

    def _get_client(self) -> AsyncOpenAI | None:
        if not self.api_key:
            return None
        if self._client is None:
            self._client = AsyncOpenAI(
                api_key=self.api_key,
                base_url=os.getenv("OPENROUTER_BASE_URL") or "https://openrouter.ai/api/v1",
                timeout=30.0,
            )
        return self._client

    async def build(
        self,
        profile: CompanyProfile,
        *,
        use_llm: bool = True,
        output_language: OutputLanguage | None = None,
    ) -> NeedRubric:
        self.last_usage = {
            "calls": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
        }
        base = self.build_offline(profile, output_language=output_language)
        client = self._get_client() if use_llm else None
        if client is None:
            return base
        try:
            system_prompt = get_prompt("jusoor/scorer/build-rubric", RUBRIC_PROMPT)
            resp = await client.chat.completions.create(
                name="score-lead-rubric",
                metadata=trace_metadata(),
                **system_prompt.trace_kwargs,
                model=self.model,
                temperature=0,
                response_format={"type": "json_object"},
                messages=[
                    {"role": "system", "content": system_prompt.text},
                    {
                        "role": "user",
                        "content": json.dumps(
                            {
                                "company_profile": profile.model_dump(mode="json"),
                                "output_language": base.output_language,
                            },
                            ensure_ascii=False,
                        ),
                    },
                ],
            )
            usage = getattr(resp, "usage", None)
            p_tok = int(getattr(usage, "prompt_tokens", 0) or 0) if usage is not None else 0
            c_tok = int(getattr(usage, "completion_tokens", 0) or 0) if usage is not None else 0
            t_tok = int(getattr(usage, "total_tokens", 0) or (p_tok + c_tok)) if usage is not None else 0
            self.last_usage = {
                "calls": 1,
                "prompt_tokens": p_tok,
                "completion_tokens": c_tok,
                "total_tokens": t_tok,
            }
            content = resp.choices[0].message.content or ""
            parsed: dict[str, Any] = json.loads(_strip_json_fences(content))
            return NeedRubric(
                client_company=base.client_company,
                output_language=base.output_language,
                ideal_buyer_summary=str(parsed.get("ideal_buyer_summary") or base.ideal_buyer_summary),
                positive_product_indicators=_dedup_preserve(
                    [*base.positive_product_indicators, *(parsed.get("positive_product_indicators") or [])],
                    limit=100,
                ),
                target_segments=_dedup_preserve(
                    [*base.target_segments, *(parsed.get("target_segments") or [])],
                    limit=30,
                ),
                target_countries=base.target_countries,
                home_country=base.home_country,
                offering_pitch_map={
                    **base.offering_pitch_map,
                    **(parsed.get("offering_pitch_map") if isinstance(parsed.get("offering_pitch_map"), dict) else {}),
                },
                scale_tier=parsed.get("scale_tier")
                if parsed.get("scale_tier") in ("enterprise", "mid_market", "sme")
                else base.scale_tier,
                competitor_indicators=_dedup_preserve(
                    [*base.competitor_indicators, *(parsed.get("competitor_indicators") or [])],
                    limit=40,
                ),
                in_house_indicators=_dedup_preserve(
                    [*base.in_house_indicators, *(parsed.get("in_house_indicators") or [])],
                    limit=30,
                ),
                non_b2b_indicators=_dedup_preserve(
                    [*base.non_b2b_indicators, *(parsed.get("non_b2b_indicators") or [])],
                    limit=40,
                ),
                reseller_indicators=_dedup_preserve(
                    [*base.reseller_indicators, *(parsed.get("reseller_indicators") or [])],
                    limit=25,
                ),
            )
        except Exception as exc:
            logger.warning("LLM rubric build failed (%s); falling back to offline rubric.", exc)
            return base

    def build_offline(
        self,
        profile: CompanyProfile,
        *,
        output_language: OutputLanguage | None = None,
    ) -> NeedRubric:
        lang: OutputLanguage = output_language or _detect_output_language(profile)
        scale = _infer_scale_tier(profile)

        # Target segments & countries
        segments = _dedup_preserve([*profile.target_buyer_segments, *profile.stated_customers], limit=25)
        countries_raw = ([profile.country] if profile.country else []) + list(profile.geography_served)
        countries = _dedup_preserve(
            [c for c in countries_raw if len(c.strip()) <= 40 and "not named" not in c.lower()],
            limit=20,
        )

        # Extract supplier offering terms to expand into buyer need terms & competitor signatures
        offering_blob = fold_text(
            " ".join(
                [
                    profile.primary_domain,
                    *profile.secondary_domains,
                    *[o.name for o in profile.offerings],
                    *[o.category for o in profile.offerings],
                    *[o.description for o in profile.offerings],
                ]
            )
        )
        offering_tokens = tokenize(offering_blob, min_len=3)

        positive_indicators: list[str] = []
        in_house_indicators: list[str] = list(_DEFAULT_IN_HOUSE_INDICATORS)
        competitor_indicators: list[str] = [
            profile.primary_domain,
            *profile.secondary_domains,
        ]

        # Apply domain expansion rules
        matched_rule = False
        for triggers, buyer_terms, rival_terms in _NEED_EXPANSION_RULES:
            if any(fold_text(t) in offering_blob for t in triggers):
                positive_indicators.extend(buyer_terms)
                in_house_indicators.extend(rival_terms)
                competitor_indicators.extend(rival_terms)
                matched_rule = True

        # Always add informative tokens from stated customers & target buyer segments
        for seg in segments:
            positive_indicators.append(seg)
            for tok in tokenize(seg, min_len=3):
                if tok not in _GENERIC_TOKENS:
                    positive_indicators.append(tok)

        if not matched_rule:
            for tok in offering_tokens:
                if tok not in _GENERIC_TOKENS:
                    positive_indicators.append(tok)

        # Offering pitch map (used for plain-language pitch_angle)
        pitch_map: dict[str, str] = {}
        cert_hint = ""
        for sig in profile.size_signals:
            if "iso" in fold_text(sig) or "clean room" in fold_text(sig) or "gmp" in fold_text(sig):
                cert_hint = sig
                break
        primary_offering = (
            profile.offerings[0].name if profile.offerings else profile.primary_domain
        )
        for seg in segments:
            if lang == "ar":
                pitch = f"{primary_offering} مخصصة لقطاع {seg}"
                if cert_hint:
                    pitch += f" ({cert_hint})"
            else:
                pitch = f"{primary_offering} tailored for {seg}"
                if cert_hint:
                    pitch += f" with {cert_hint}"
            pitch_map[seg] = pitch

        # Competitor names: any lead selling the exact primary domain / core offering as manufacturer
        for offering in profile.offerings:
            if offering.name:
                competitor_indicators.append(offering.name)

        if lang == "ar":
            summary = (
                f"شركة B2B تحتاج إلى {primary_offering}"
                + (f" في قطاعات {', '.join(segments[:3])}" if segments else "")
                + (f" ضمن {', '.join(countries[:3])}" if countries else "")
                + "."
            )
        else:
            summary = (
                f"B2B buyer actively using {primary_offering}"
                + (f" across {', '.join(segments[:3])}" if segments else "")
                + (f" in {', '.join(countries[:3])}" if countries else "")
                + "."
            )

        return NeedRubric(
            client_company=profile.company_name,
            output_language=lang,
            ideal_buyer_summary=summary,
            positive_product_indicators=_dedup_preserve(positive_indicators, limit=100),
            target_segments=segments,
            target_countries=countries,
            home_country=profile.country,
            offering_pitch_map=pitch_map,
            scale_tier=scale,
            competitor_indicators=_dedup_preserve(competitor_indicators, limit=40),
            in_house_indicators=_dedup_preserve(in_house_indicators, limit=30),
            non_b2b_indicators=list(_DEFAULT_NON_B2B_INDICATORS),
            reseller_indicators=list(_DEFAULT_RESELLER_INDICATORS),
        )
