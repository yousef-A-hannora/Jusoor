"""Scale-adaptive Silver+ qualification, proxy scale estimation, and automatic backfill."""

from __future__ import annotations

import os
import re
from typing import Any, Literal

from agents.scorer.evidence import extract_domain, fold_text, is_company_email, normalize_phone
from shared.db.duckdb_repository import normalize_country_codes
from shared.tickets import OPT_OUT_FILTER

EstimatedScale = Literal["micro_sme", "sme", "mid_enterprise"]

SILVER_BACKFILL_THRESHOLD = int(os.environ.get("SILVER_BACKFILL_THRESHOLD", "100"))
SILVER_SCORE_CAP = 69

_SOCIAL_DOMAINS: frozenset[str] = frozenset({
    "facebook.com", "instagram.com", "twitter.com", "x.com", "tiktok.com",
    "youtube.com", "linkedin.com", "linktr.ee", "wa.me", "whatsapp.com",
    "snapchat.com", "t.me", "telegram.me",
})

_AUTHORITATIVE_SOURCES: frozenset[str] = frozenset({
    "wikidata_companies", "gleif_lei", "kuwait_tl",
})

_B2B_DIRECTORY_SOURCES: frozenset[str] = frozenset({
    "guidesaudi_com", "dalileg_com", "yello_eg", "yello_ae", "yello_kw", "saudidir_com",
})

_ENTERPRISE_LEGAL_RE = re.compile(
    r"(?<!\w)(?:group|holding|holdings|s\.?a\.?e|jsc|pjsc|international|global|corporation|"
    r"مجموعة|مجموعه|القابضة|القابضه|الدولية|الدوليه|المساهمة|المساهمه|العالمية|العالميه)(?!\w)",
    re.IGNORECASE | re.UNICODE,
)

_B2B_NAME_HINT_RE = re.compile(
    r"(?:factory|manufactur|industrial|industries|packaging|plastics|pharma|steel|chemicals|"
    r"contracting|engineering|logistics|warehouse|wholesale|printing|bakery|workshop|machin|"
    r"textile|food|dairy|مصنع|مصانع|صناع|تعبئة|تعبئه|تغليف|بلاستيك|دوائ|حديد|صلب|كيماو|"
    r"مقاولات|هندس|نقل|شحن|تخزين|جملة|جمله|مطابع|مطبعة|مطبعه|مخبز|ورشة|ورشه|معادن|منسوجات|أغذية|اغذيه|غذائ)",
    re.IGNORECASE | re.UNICODE,
)

_MEDICAL_LAB_NAME_RE = re.compile(
    r"(?:معمل\s*د\.|معمل\s*تحاليل|مختبر\s*طبي|مختبر\s*د\.|dr\.?\s*\w+.*lab|medical\s*lab|diagnostic\s*lab|pathology)",
    re.IGNORECASE | re.UNICODE,
)

_B2C_PATTERNS: dict[str, tuple[re.Pattern[str], tuple[str, ...]]] = {
    "restaurant": (
        re.compile(r"(?:restaurant|dining|burger|pizza|shawarma|fast.?food|مطعم|مطاعم)", re.I | re.U),
        ("restaurant", "restaurants", "dining", "horeca", "foodservice", "kitchen", "catering", "مطعم", "مطاعم", "فنادق"),
    ),
    "cafe": (
        re.compile(r"(?:cafe|café|coffee.?shop|juice|dessert|ice.?cream|كافيه|مقهى|مقهي|قهوة|عصائر)", re.I | re.U),
        ("cafe", "coffee", "horeca", "bakery", "kitchen", "كافيه", "مقهى", "قهوه"),
    ),
    "salon_beauty": (
        re.compile(r"(?:beauty.?salon|hair.?salon|barber|\bspa\b|nail|massage|صالون|حلاق|تجميل|سبا)", re.I | re.U),
        ("salon", "beauty", "cosmetic", "spa", "صالون", "تجميل", "مستحضرات"),
    ),
    "clinic_dental": (
        re.compile(r"(?:dental.?clinic|doctors?.?office|outpatient|clinic|dentist|عيادة|عياده|أسنان|اسنان|دكتور)", re.I | re.U),
        ("clinic", "dental", "medical", "healthcare", "doctor", "عيادة", "عياده", "طبي", "أسنان"),
    ),
    "pharmacy": (
        re.compile(r"(?:pharmacy|drugstore|صيدلية|صيدليه|صيدليات)", re.I | re.U),
        ("pharmacy", "pharmacies", "pharma", "medical", "صيدلية", "صيدليه", "أدوية"),
    ),
    "grocery_retail": (
        re.compile(r"(?:grocery|supermarket|convenience.?store|minimarket|بقالة|بقاله|سوبر.?ماركت)", re.I | re.U),
        ("grocery", "supermarket", "retail", "fmcg", "سوبر", "بقالة", "تجزئة"),
    ),
    "clothing_shopping": (
        re.compile(r"(?:clothing.?store|womens.?clothing|boutique|mobile.?phone.?store|shopping|jewelry|florist|ملابس|بوتيك|متجر|محل|موبايل)", re.I | re.U),
        ("clothing", "apparel", "fashion", "retail", "shopping", "boutique", "ملابس", "أزياء", "متاجر"),
    ),
    "gym_fitness": (
        re.compile(r"(?:\bgym\b|fitness|health.?club|نادي|جيم|لياقة)", re.I | re.U),
        ("gym", "fitness", "sports", "نادي", "جيم", "لياقة"),
    ),
    "school_edu": (
        re.compile(r"(?:preschool|kindergarten|primary.?school|high.?school|\bschool\b|مدرسة|مدرسه|حضانة|حضانه)", re.I | re.U),
        ("school", "education", "university", "training", "مدرسة", "مدارس", "تعليم"),
    ),
    "bakery": (
        re.compile(r"(?:bakery|pastry|مخبز|مخابز|حلواني)", re.I | re.U),
        ("bakery", "bakeries", "pastry", "food", "flour", "oven", "kitchen", "مخبز", "مخابز", "غذائ"),
    ),
    "hotel": (
        re.compile(r"(?:hotel|resort|lodging|hostel|فندق|فنادق|منتجع)", re.I | re.U),
        ("hotel", "hotels", "hospitality", "resort", "lodging", "horeca", "laundry", "فندق", "فنادق", "ضيافة"),
    ),
    "hospital": (
        re.compile(r"(?:hospital|medical.?center|مستشفى|مستشفي|مركز\s*طبي)", re.I | re.U),
        ("hospital", "hospitals", "healthcare", "medical", "مستشفى", "مستشفي", "طبي"),
    ),
    "medical_lab": (
        re.compile(r"(?:laboratory.?testing|diagnostic.?lab|medical.?lab)", re.I | re.U),
        ("lab", "laboratory", "medical", "diagnostic", "healthcare", "مختبر", "معمل", "طبي"),
    ),
}

_CLEAR_B2B_INDUSTRY_RE = re.compile(
    r"(?:manufactur|factory|industrial|contracting|construction|wholesal|supplier|distributor|"
    r"logistics|warehouse|freight|shipping|packaging|plastic|chemical|steel|metal|machinery|"
    r"printing|engineering|energy|oil|gas|pharma|textile|agricultural|automotive.?parts|equipment|"
    r"صناع|مصنع|كيماو|بلاستيك|مقاولات|تغليف|تعبئ|حديد|صلب|هندس|مستلزمات|تصدير|استيراد|"
    r"جمله|جملة|نقل|شحن|تخزين|مطابع|ورق|غذائ|منسوجات|بترول|معدات)",
    re.IGNORECASE | re.UNICODE,
)


def is_social_domain(domain: str | None) -> bool:
    dom = extract_domain(domain)
    if not dom:
        return False
    return dom in _SOCIAL_DOMAINS or any(dom.endswith("." + s) for s in _SOCIAL_DOMAINS)


def has_corporate_domain(domain: str | None, website: str | None = None) -> bool:
    dom = extract_domain(domain or website)
    return bool(dom and not is_social_domain(dom))


def build_target_terms(plan: dict[str, Any] | None, client_segments: list[str] | None = None) -> set[str]:
    terms: set[str] = set()
    raw_items: list[str] = []
    if plan:
        raw_items.extend(str(x) for x in (plan.get("categories") or []))
        raw_items.extend(str(x) for x in (plan.get("priority_keywords") or []))
        if plan.get("ideal_buyer"):
            raw_items.append(str(plan["ideal_buyer"]))
    if client_segments:
        raw_items.extend(str(x) for x in client_segments)
    for item in raw_items:
        folded = fold_text(item)
        if not folded:
            continue
        terms.add(folded)
        for tok in re.split(r"[^\w]+", folded):
            if len(tok) >= 3:
                terms.add(tok)
    return terms


def _is_blocked_b2c(company: dict[str, Any], target_terms: set[str]) -> bool:
    ind = str(company.get("industry") or "")
    name = str(company.get("company_name") or "")
    if _MEDICAL_LAB_NAME_RE.search(name):
        allow_words = _B2C_PATTERNS["medical_lab"][1]
        if not any(fold_text(w) in target_terms for w in allow_words):
            return True
    for pattern, allow_words in _B2C_PATTERNS.values():
        if pattern.search(ind):
            if not any(fold_text(w) in target_terms for w in allow_words):
                return True
    return False


def estimate_company_scale(
    company: dict[str, Any],
    *,
    source_count: int = 1,
    sources: set[str] | None = None,
) -> tuple[EstimatedScale, list[str]]:
    """Deterministic proxy scale ladder when `head_count` / `company_stage` are unavailable."""
    points = 0
    signals: list[str] = []
    src_set = {str(s).strip().lower() for s in (sources or set()) if s}
    name = str(company.get("company_name") or "")
    corp_dom = has_corporate_domain(company.get("domain"), company.get("website"))

    if corp_dom:
        points += 2
        signals.append("corporate_domain")
    if is_company_email(company.get("email")):
        points += 1
        signals.append("company_email")
    if _ENTERPRISE_LEGAL_RE.search(name):
        points += 2
        signals.append("enterprise_legal_suffix")
    if src_set & _AUTHORITATIVE_SOURCES:
        points += 2
        signals.append("authoritative_source")
    if source_count >= 3:
        points += 2
        signals.append("sources_3plus")
    elif source_count == 2:
        points += 1
        signals.append("sources_2")
    if src_set & _B2B_DIRECTORY_SOURCES:
        points += 1
        signals.append("b2b_directory")
    if str(company.get("industry_source") or "").lower() == "page":
        points += 1
        signals.append("page_verified_industry")
    if _B2B_NAME_HINT_RE.search(name):
        points += 1
        signals.append("b2b_name_hint")

    if points >= 4 and corp_dom:
        return "mid_enterprise", signals
    if points >= 2:
        return "sme", signals
    return "micro_sme", signals


def qualifies_silver_plus(
    company: dict[str, Any],
    *,
    client_scale_tier: str = "mid_market",
    target_terms: set[str] | None = None,
    source_count: int = 1,
    sources: set[str] | None = None,
) -> tuple[bool, EstimatedScale, list[str]]:
    """Apply B2C exclusion + scale-tiered essentials gate for Silver+ eligibility."""
    terms = target_terms or set()
    name = str(company.get("company_name") or "").strip()
    country = str(company.get("country") or "").strip()
    industry = str(company.get("industry") or "").strip()

    scale, signals = estimate_company_scale(company, source_count=source_count, sources=sources)
    if len(name) < 2 or not country or not industry:
        return False, scale, signals

    if _is_blocked_b2c(company, terms):
        return False, scale, signals

    phone = normalize_phone(company.get("phone"), country=country)
    has_phone = bool(phone)
    has_email = is_company_email(company.get("email"))
    corp_dom = has_corporate_domain(company.get("domain"), company.get("website"))
    has_b2b_hint = bool(_B2B_NAME_HINT_RE.search(name))
    has_b2b_ind = bool(_CLEAR_B2B_INDUSTRY_RE.search(industry))
    has_legal = "enterprise_legal_suffix" in signals
    has_auth = "authoritative_source" in signals

    if scale == "mid_enterprise":
        ok = corp_dom and (has_phone or has_email) and (
            (has_phone and has_email) or source_count >= 2 or has_legal or has_auth
        )
        return ok, scale, signals

    if scale == "sme":
        ok = (has_phone or has_email) and (corp_dom or has_email or source_count >= 2 or has_b2b_hint)
        return ok, scale, signals

    # micro_sme: phone-only workshops/factories are allowed ONLY for SME clients.
    if client_scale_tier != "sme":
        return False, scale, signals
    ind_folded = fold_text(industry)
    explicit_target = any(len(t) >= 4 and t in ind_folded for t in terms)
    ok = has_phone and (has_b2b_ind or has_b2b_hint or explicit_target)
    return ok, scale, signals


def _scale_rank(scale: EstimatedScale) -> int:
    return {"mid_enterprise": 2, "sme": 1, "micro_sme": 0}[scale]


def find_silver_backfill(
    conn,
    client,
    plan: dict[str, Any],
    *,
    needed: int,
    exclude_ids: set[int] | None = None,
    client_scale_tier: str = "mid_market",
) -> list[tuple[int, float, str, EstimatedScale]]:
    """Find qualified Silver+ companies to backfill thin Gold results (< 100)."""
    if needed <= 0:
        return []

    countries = sorted(normalize_country_codes(plan.get("countries") or []))
    target_terms = build_target_terms(plan, getattr(client, "target_buyer_segments", None))

    kw_candidates: list[str] = []
    for raw in [*(plan.get("categories") or []), *(plan.get("priority_keywords") or [])]:
        word = str(raw).strip()
        if len(word) >= 3 and word.lower() not in {k.lower() for k in kw_candidates}:
            kw_candidates.append(word)
        if len(kw_candidates) >= 20:
            break
    if not kw_candidates:
        return []

    patterns = ["%" + w + "%" for w in kw_candidates]
    excluded = sorted(exclude_ids or set())
    fetch_limit = max(needed * 6, 120)

    rows = conn.execute(
        """SELECT c.*,
                  coalesce(s.src_cnt, 0) AS source_count,
                  coalesce(s.sources, ARRAY[]::text[]) AS sources
           FROM core.companies c
           LEFT JOIN (
               SELECT company_key,
                      count(DISTINCT source)::int AS src_cnt,
                      array_agg(DISTINCT source) AS sources
               FROM analytics.company_sources
               GROUP BY company_key
           ) s ON s.company_key = c.company_key
           WHERE c.data_level = 'silver'
             AND (%s::text[] = '{}' OR c.country = ANY(%s))
             AND c.industry IS NOT NULL
             AND (c.phone IS NOT NULL OR c.email IS NOT NULL)
             AND NOT (c.company_id = ANY(%s::int[]))
             AND (c.industry ILIKE ANY(%s) OR c.company_name ILIKE ANY(%s))
             """ + OPT_OUT_FILTER + """
           LIMIT %s""",
        (countries, countries, excluded, patterns, patterns, fetch_limit),
    ).fetchall()

    client_name_low = fold_text(getattr(client, "company_name", ""))
    client_domain = extract_domain(getattr(client, "primary_domain", "") or "") or ""
    folded_kws = [fold_text(w) for w in kw_candidates if fold_text(w)]

    picked: list[tuple[tuple[float, int, int], tuple[int, float, str, EstimatedScale]]] = []
    for row in rows:
        cname = str(row.get("company_name") or "")
        if client_name_low and fold_text(cname) == client_name_low:
            continue
        row_dom = extract_domain(row.get("domain") or row.get("website"))
        if client_domain and "." in client_domain and row_dom == client_domain:
            continue

        src_count = int(row.get("source_count") or 0)
        src_set = set(row.get("sources") or [])
        ok, scale, signals = qualifies_silver_plus(
            row,
            client_scale_tier=client_scale_tier,
            target_terms=target_terms,
            source_count=src_count,
            sources=src_set,
        )
        if not ok:
            continue

        ind_folded = fold_text(row.get("industry"))
        name_folded = fold_text(cname)
        ind_hits = sum(1 for kw in folded_kws if kw in ind_folded)
        name_hits = sum(1 for kw in folded_kws if kw in name_folded)
        match_strength = min(1.0, (ind_hits * 0.25 + name_hits * 0.15))
        scale_bonus = {"mid_enterprise": 0.12, "sme": 0.08, "micro_sme": 0.02}[scale]
        source_bonus = 0.06 if src_count >= 2 else 0.0
        fit_score = round(max(0.25, min(0.65, 0.28 + match_strength * 0.25 + scale_bonus + source_bonus)), 3)

        explanation = (
            f"Silver+ backfill ({scale}): matched by industry '{row.get('industry')}'"
            + (f" ({src_count} sources)" if src_count >= 2 else "")
        )
        picked.append((
            (fit_score, _scale_rank(scale), src_count),
            (int(row["company_id"]), fit_score, explanation, scale),
        ))

    picked.sort(key=lambda pair: pair[0], reverse=True)
    return [item for _, item in picked[:needed]]
