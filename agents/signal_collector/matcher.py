"""Deterministic reverse entity matching from feed items to core.companies (zero-guess policy)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, Literal

from agents.scorer.evidence import extract_domain, fold_text, has_arabic, normalize_country_code
from agents.scorer.live_search import _GENERIC_NAME_WORDS
from agents.scorer.signals import contains_whole_phrase

MatchMethod = Literal["domain", "ticker", "name_country"]

_TOKEN_SPLIT_RE = re.compile(r"[^\w]+", re.UNICODE)
_TICKER_HINT_CLEAN_RE = re.compile(
    r"^(?:TADAWUL|TASI|تداول|EGX|ADX|DFM|QSE|KSE|BHB|MSM|ASE)\s*[:\-]?\s*|\.(?:SR|SE|CA|AD|DU|KW|QA|BH|OM|AM)$",
    re.IGNORECASE,
)

# Small curated seed of major regional tickers -> canonical domain (extendable via YAML/DB).
DEFAULT_TICKER_DOMAIN_MAP: dict[str, str] = {
    "JUFO": "juhayna.com",
    "EFID": "edita.com.eg",
    "DOMT": "domty.org",
    "POUL": "cpg.com.eg",
    "RAYA": "rayafoods.org",
    "2280": "almarai.com",
    "2270": "sadafco.com",
    "2281": "tanmiah.com",
    "2285": "arabianmills.com",
    "2050": "savola.com",
    "6010": "nadec.com.sa",
    "6001": "halwani.com",
}

# All 8 target countries for prose geo matching. Bare 2-letter ISO codes (eg, sa, ae, kw, bh, qa, om, jo)
# are intentionally excluded from prose matching (avoiding "e.g.", "S.A.", etc.) and handled only via country_hint.
_COUNTRY_ALIASES: dict[str, tuple[str, ...]] = {
    "EG": (
        "egypt", "مصر", "cairo", "القاهره", "alexandria", "الاسكندريه",
        "giza", "الجيزه", "6th of october", "اكتوبر", "10th of ramadan", "العاشر من رمضان",
        "sadat city", "مدينه السادات", "obour", "العبور",
    ),
    "SA": (
        "saudi", "saudi arabia", "ksa", "السعوديه", "المملكه العربيه السعوديه",
        "riyadh", "الرياض", "jeddah", "جده", "dammam", "الدمام", "khobar", "الخبر", "jubail", "الجبيل",
    ),
    "AE": (
        "uae", "united arab emirates", "emirates", "الامارات",
        "dubai", "دبي", "abu dhabi", "ابوظبي", "sharjah", "الشارقه", "ajman", "عجمان", "ras al khaimah",
    ),
    "KW": (
        "kuwait", "الكويت", "shuwaikh", "الشويخ", "salmiya", "السالميه", "ahmadi", "الاحمدي",
    ),
    "BH": (
        "bahrain", "البحرين", "manama", "المنامه", "muharraq", "المحرق",
    ),
    "QA": (
        "qatar", "قطر", "doha", "الدوحه",
    ),
    "OM": (
        "oman", "عمان", "سلطنه عمان", "muscat", "مسقط", "sohar", "صحار", "salalah", "صلاله",
    ),
    "JO": (
        "jordan", "الاردن", "amman", "عمان", "zarqa", "الزرقاء", "aqaba", "العقبه",
    ),
}

# Common sector, product, and geographic nouns that must never trigger single-word brand matches on their own.
_SECTOR_AND_GEO_GENERIC_WORDS: frozenset[str] = frozenset(
    fold_text(w)
    for w in (
        "food", "foods", "foodstuff", "foodstuffs", "beverage", "beverages", "dairy", "milk",
        "cheese", "juice", "juices", "bakery", "bakeries", "flour", "mills", "mill", "grain",
        "grains", "sugar", "oil", "oils", "edible", "snack", "snacks", "confectionery", "sweets",
        "chocolate", "poultry", "meat", "meats", "seafood", "fish", "frozen", "fresh", "organic",
        "agro", "agricultural", "agriculture", "farm", "farms", "farming",
        "plastic", "plastics", "packaging", "pack", "carton", "cartons", "paper", "board",
        "corrugated", "glass", "bottle", "bottles", "container", "containers", "printing", "print",
        "label", "labels",
        "steel", "iron", "metal", "metals", "aluminum", "aluminium", "copper", "cable", "cables",
        "wire", "pipes", "pipe", "cement", "concrete", "ceramic", "ceramics", "building",
        "materials", "construction", "real", "estate", "development", "developments", "properties",
        "property",
        "pharma", "pharmaceutical", "pharmaceuticals", "medical", "medicine", "medicines",
        "health", "healthcare", "hospital", "hospitals", "clinic", "clinics", "lab", "labs",
        "laboratories", "laboratory", "cosmetic", "cosmetics", "beauty", "care", "detergent",
        "detergents",
        "chemical", "chemicals", "petrochemical", "petrochemicals", "fertilizer", "fertilizers",
        "paint", "paints", "coating", "coatings",
        "logistics", "transport", "transportation", "shipping", "freight", "cargo", "marine",
        "aviation", "storage", "warehousing", "warehouse", "supply", "chain", "distribution",
        "distributor", "distributors", "retail", "wholesale", "market", "markets", "supermarket",
        "hypermarket", "stores", "store",
        "energy", "power", "solar", "electric", "electrical", "electronics", "water", "gas",
        "petroleum", "mining",
        "tech", "technology", "technologies", "digital", "software", "telecom", "communications",
        "media", "press", "publishing",
        "investment", "investments", "capital", "finance", "financial", "bank", "banking",
        "insurance", "leasing", "commercial", "business", "management", "consulting", "consultancy",
        "textile", "textiles", "garment", "garments", "apparel", "cotton", "leather", "furniture",
        "wood", "timber", "automotive", "motors", "motor", "machinery", "equipment", "tools",
        "appliances",
        "delta", "nile", "sinai", "suez", "october", "ramadan", "sadat", "obour", "arabia",
        "arabian", "emirates", "levant", "mena", "east", "west", "north", "south", "central",
        "cairo", "riyadh", "jeddah", "dubai", "dammam", "alexandria", "giza", "sharjah",
        "kuwait", "bahrain", "qatar", "oman", "jordan", "doha", "muscat", "amman", "manama",
        "saudi", "egypt", "egyptian", "golden", "gold", "silver", "royal", "first", "prime",
        "premier", "future", "new", "green", "white", "blue", "star",
        "غذائية", "الغذائية", "أغذية", "الأغذية", "ألبان", "الألبان", "حليب", "عصائر", "عصير",
        "مخابز", "مطاحن", "سكر", "زيوت", "دواجن", "لحوم", "أسماك", "زراعية", "الزراعية", "مزارع",
        "بلاستيك", "البلاستيك", "تغليف", "التغليف", "تعبئة", "التعبئة", "كرتون", "ورق", "الورق",
        "زجاج", "عبوات", "طباعة",
        "حديد", "الحديد", "صلب", "الصلب", "معادن", "المعادن", "أسمنت", "الأسمنت", "سيراميك",
        "بناء", "تعمير", "عقارية", "العقارية", "تطوير",
        "أدوية", "الأدوية", "دوائية", "الدوائية", "طبية", "الطبية", "مستشفى", "مستشفيات",
        "تجميل", "منظفات",
        "كيماويات", "الكيماويات", "كيميائية", "بتروكيماويات", "أسمدة", "دهانات",
        "لوجستيات", "اللوجستية", "نقل", "النقل", "شحن", "توزيع", "التوزيع", "تخزين", "أسواق",
        "طاقة", "الطاقة", "كهرباء", "مياه", "المياه", "بترول", "تعدين",
        "تكنولوجيا", "تقنية", "برمجيات", "اتصالات", "استثمار", "الاستثمار", "مالية", "المالية", "تأمين",
        "نسيج", "ملابس", "قطن", "أثاث", "أخشاب", "سيارات", "معدات",
        "النيل", "نيل", "الدلتا", "دلتا", "سيناء", "السويس", "الخليج", "خليج",
        "السعودية", "سعودية", "المصرية", "مصرية", "الإماراتية", "الكويتية",
        "الأردنية", "القطرية", "العمانية", "البحرينية",
        "صناعات", "منتجات", "مواد", "توريدات", "مشروعات", "مشاريع",
    )
)
_MATCHER_GENERIC_WORDS: frozenset[str] = _GENERIC_NAME_WORDS | _SECTOR_AND_GEO_GENERIC_WORDS
_AR_PROCLITICS: tuple[str, ...] = ("وال", "بال", "كال", "فال", "لل", "ال", "و", "ل")


def _is_generic_token(tok: str) -> bool:
    if tok in _MATCHER_GENERIC_WORDS:
        return True
    if has_arabic(tok):
        for pref in _AR_PROCLITICS:
            if tok.startswith(pref):
                stem = tok[len(pref):]
                if len(stem) >= 3 and stem in _MATCHER_GENERIC_WORDS:
                    return True
    return False


@dataclass(frozen=True)
class CompanyTarget:
    company_id: int | None
    company_key: str
    company_name: str
    country: str
    city: str | None = None
    domain: str | None = None
    website: str | None = None
    company_name_ar: str | None = None


@dataclass(frozen=True)
class MatchResult:
    company: CompanyTarget
    method: MatchMethod
    confidence: float


def _normalize_domain_value(raw: str | None) -> str:
    if not raw:
        return ""
    return (extract_domain(raw) or raw.strip().lower().removeprefix("www.")).strip().lower()


def _compile_ticker_pattern(sym: str) -> re.Pattern[str]:
    esc = re.escape(sym)
    if sym.isdigit():
        # Numeric tickers (e.g. 2050, 2280): require explicit exchange prefix or .SR/.SE suffix.
        return re.compile(
            rf"(?:(?<!\w)(?:(?i:TADAWUL|TASI)|تداول)\s*[:\-]?\s*{esc}(?![A-Za-z0-9_]))"
            rf"|(?:(?<![A-Za-z0-9_]){esc}\.(?i:SR|SE)(?![A-Za-z0-9_]))"
        )
    # Alphabetic tickers (e.g. JUFO, POUL): require uppercase exact token + ticker context.
    return re.compile(
        rf"(?:[\(\[]\s*{esc}\s*[\)\]])"
        rf"|(?:(?<![A-Za-z0-9_])(?i:EGX|TADAWUL|TASI|ADX|DFM|QSE|KSE|BHB|MSM|ASE)\s*[:\-]?\s*{esc}(?![A-Za-z0-9_]))"
        rf"|(?:(?<![A-Za-z0-9_]){esc}\.(?:CA|SR|SE|AD|DU|KW|QA|BH|OM|AM)(?![A-Za-z0-9_]))"
    )


def _name_tokens(text: str | None, city: str | None = None, country: str | None = None) -> list[str]:
    folded = fold_text(text)
    if not folded:
        return []
    exclude = set(_MATCHER_GENERIC_WORDS)
    for extra in (city, country):
        if extra:
            exclude.update(t for t in _TOKEN_SPLIT_RE.split(fold_text(extra)) if t)
    tokens = [t for t in _TOKEN_SPLIT_RE.split(folded) if len(t) >= 3 and t not in exclude and not _is_generic_token(t)]
    return list(dict.fromkeys(tokens))


def _text_mentions_geo(folded_blob: str, country_code: str, city: str | None, hint_country: str | None) -> bool:
    if hint_country:
        return normalize_country_code(hint_country) == country_code
    if city:
        city_folded = fold_text(city)
        if city_folded and contains_whole_phrase(folded_blob, city_folded):
            return True
    for alias in _COUNTRY_ALIASES.get(country_code, ()):
        if contains_whole_phrase(folded_blob, alias):
            return True
    return False


class EntityMatcher:
    """Deterministic multi-key matcher: domain -> ticker -> normalized EN/AR name + country/city.

    Zero-guess rule: returns None when 0 companies match or >=2 distinct companies tie.
    """

    def __init__(
        self,
        companies: Iterable[CompanyTarget],
        *,
        ticker_map: dict[str, str] | None = None,
    ):
        self._companies: list[CompanyTarget] = list(companies)
        self._by_domain: dict[str, list[CompanyTarget]] = {}
        self._by_folded_name: dict[str, list[CompanyTarget]] = {}
        self._folded_by_anchor: dict[str, list[tuple[str, tuple[str, ...]]]] = {}
        self._by_token: dict[str, list[int]] = {}
        self._distinctive_en: list[tuple[str, ...]] = []
        self._distinctive_ar: list[tuple[str, ...]] = []
        self._ticker_map: dict[str, str] = {}
        self._ticker_patterns: list[tuple[str, re.Pattern[str]]] = []

        merged_tickers = {**DEFAULT_TICKER_DOMAIN_MAP, **(ticker_map or {})}
        for raw_sym, raw_dom in merged_tickers.items():
            sym = str(raw_sym or "").strip().upper()
            dom = _normalize_domain_value(raw_dom)
            if sym and dom:
                self._ticker_map[sym] = dom
                if len(sym) >= 3:
                    self._ticker_patterns.append((sym, _compile_ticker_pattern(sym)))

        for idx, comp in enumerate(self._companies):
            dom = _normalize_domain_value(comp.domain or comp.website)
            if dom:
                self._by_domain.setdefault(dom, []).append(comp)
            for raw_name in (comp.company_name, comp.company_name_ar):
                fn = fold_text(raw_name)
                if len(fn) >= 3:
                    self._by_folded_name.setdefault(fn, []).append(comp)
            en_toks = tuple(_name_tokens(comp.company_name, comp.city, comp.country))
            ar_toks = tuple(_name_tokens(comp.company_name_ar, comp.city, comp.country))
            self._distinctive_en.append(en_toks)
            self._distinctive_ar.append(ar_toks)
            for tok in dict.fromkeys(en_toks + ar_toks):
                self._by_token.setdefault(tok, []).append(idx)

        # Index folded full names (len >= 4) by their best anchor word (preferring non-generic longest word)
        # so Step 3 never scans all companies with regex on every feed item.
        for fn in self._by_folded_name:
            if len(fn) < 4:
                continue
            words = tuple(w for w in _TOKEN_SPLIT_RE.split(fn) if w)
            if not words:
                continue
            non_generic = [w for w in words if not _is_generic_token(w)]
            anchor = max(non_generic or words, key=len)
            self._folded_by_anchor.setdefault(anchor, []).append((fn, words))

    @classmethod
    def from_postgres(cls, conn, *, data_levels: tuple[str, ...] = ("gold", "silver")) -> EntityMatcher:
        # Note: core.companies has no separate company_name_ar column; rows whose company_name
        # contains Arabic script automatically populate company_name_ar as well.
        rows = conn.execute(
            """SELECT company_id, company_key, company_name, country, city, domain, website
               FROM core.companies
               WHERE data_level = ANY(%s)
                 AND coalesce(company_name, '') <> ''
                 AND (data_level = 'gold' OR domain IS NOT NULL)      -- silver without a website: mostly names from maps
            """,
            (list(data_levels),),
        ).fetchall()
        targets = [
            CompanyTarget(
                company_id=row["company_id"],
                company_key=row["company_key"],
                company_name=row["company_name"],
                country=normalize_country_code(row["country"]),
                city=row["city"],
                domain=row["domain"],
                website=row["website"],
                company_name_ar=row["company_name"] if has_arabic(row["company_name"]) else None,
            )
            for row in rows
        ]
        return cls(targets)

    @staticmethod
    def _unique_or_none(matches: list[CompanyTarget], method: MatchMethod, confidence: float) -> MatchResult | None:
        unique = {m.company_key: m for m in matches}
        if len(unique) == 1:
            only = next(iter(unique.values()))
            return MatchResult(company=only, method=method, confidence=confidence)
        return None

    def match(
        self,
        text: str,
        *,
        url: str | None = None,
        entity_hint: str | None = None,
        country_hint: str | None = None,
        ticker_hint: str | None = None,
        outbound_domains: Iterable[str] = (),
    ) -> MatchResult | None:
        # 1. Exact domain match (highest precision)
        domains_to_check: list[str] = []
        if url:
            dom = extract_domain(url)
            if dom:
                domains_to_check.append(dom)
        for raw_d in outbound_domains:
            dom = extract_domain(raw_d)
            if dom:
                domains_to_check.append(dom)
        dom_matches: list[CompanyTarget] = []
        for dom in dict.fromkeys(domains_to_check):
            dom_matches.extend(self._by_domain.get(dom, []))
        if dom_matches:
            return self._unique_or_none(dom_matches, "domain", 0.99)

        # 2. Exchange ticker / symbol match (strict word boundaries + exchange/ticker context)
        tickers: list[str] = []
        if ticker_hint:
            raw_hint = ticker_hint.strip().upper()
            cleaned_hint = _TICKER_HINT_CLEAN_RE.sub("", raw_hint).strip().upper()
            for candidate_sym in (raw_hint, cleaned_hint):
                if candidate_sym and candidate_sym in self._ticker_map:
                    tickers.append(candidate_sym)
                    break
        if text:
            for sym, pattern in self._ticker_patterns:
                if pattern.search(text):
                    tickers.append(sym)
        ticker_matches: list[CompanyTarget] = []
        for sym in dict.fromkeys(tickers):
            dom = self._ticker_map.get(sym)
            if dom:
                ticker_matches.extend(self._by_domain.get(dom, []))
        if ticker_matches:
            return self._unique_or_none(ticker_matches, "ticker", 0.95)

        # 3. Exact normalized EN/AR name + country/city check (pre-filtered by token index)
        blob = fold_text(f"{entity_hint or ''} {text}")
        if not blob:
            return None

        if entity_hint:
            eh_folded = fold_text(entity_hint)
            if eh_folded in self._by_folded_name:
                candidates = self._by_folded_name[eh_folded]
                geo_ok = [
                    c for c in candidates
                    if not c.country or _text_mentions_geo(blob, normalize_country_code(c.country), c.city, country_hint)
                ]
                if len({c.company_key for c in geo_ok}) == 1:
                    return self._unique_or_none(geo_ok, "name_country", 0.92)
                if len({c.company_key for c in geo_ok}) > 1:
                    return None

        blob_tokens = {t for t in _TOKEN_SPLIT_RE.split(blob) if t}
        if not blob_tokens:
            return None

        exact_hits: list[CompanyTarget] = []
        checked_fns: set[str] = set()
        for tok in blob_tokens:
            for fn, fn_words in self._folded_by_anchor.get(tok, ()):
                if fn in checked_fns:
                    continue
                checked_fns.add(fn)
                if not all(w in blob_tokens for w in fn_words):
                    continue
                if contains_whole_phrase(blob, fn):
                    for c in self._by_folded_name[fn]:
                        if len(fn_words) == 1 and (_is_generic_token(fn) or not (c.domain or c.website)):
                            continue                 # a map entry named "That" or "Riyadh": the word is in any news item
                        cc = normalize_country_code(c.country)
                        if not cc or _text_mentions_geo(blob, cc, c.city, country_hint):
                            exact_hits.append(c)
        if exact_hits:
            return self._unique_or_none(exact_hits, "name_country", 0.90)

        # 4. Single-word distinctive brand match per language OR >=2 distinctive tokens + geo key
        candidate_indices: set[int] = set()
        for tok in blob_tokens:
            for idx in self._by_token.get(tok, ()):
                candidate_indices.add(idx)

        scored: list[tuple[int, CompanyTarget]] = []
        for idx in candidate_indices:
            en_toks = self._distinctive_en[idx]
            ar_toks = self._distinctive_ar[idx]
            en_ov = sum(1 for t in en_toks if t in blob_tokens)
            ar_ov = sum(1 for t in ar_toks if t in blob_tokens)
            single_strong = (
                (len(en_toks) == 1 and len(en_toks[0]) >= 5 and en_ov == 1 and not _is_generic_token(en_toks[0]))
                or (len(ar_toks) == 1 and len(ar_toks[0]) >= 5 and ar_ov == 1 and not _is_generic_token(ar_toks[0]))
            )
            overlap = max(en_ov, ar_ov)
            # two shared words say something about a short name, and nothing about one of ten words
            enough = (en_ov >= 2 and 2 * en_ov > len(en_toks)) or (ar_ov >= 2 and 2 * ar_ov > len(ar_toks))
            comp = self._companies[idx]
            if enough or (single_strong and (comp.domain or comp.website)):
                cc = normalize_country_code(comp.country)
                if not cc or _text_mentions_geo(blob, cc, comp.city, country_hint):
                    scored.append((overlap, comp))

        if not scored:
            return None
        best = max(s for s, _ in scored)
        top_matches = [c for s, c in scored if s == best]
        return self._unique_or_none(top_matches, "name_country", 0.80)
