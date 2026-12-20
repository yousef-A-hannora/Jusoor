"""Staged record -> company row: the same rules as the DuckDB warehouse (harness/ingest.py cleaners,
clean_desc / company_key / outreach_readiness / levels from warehouse/build.py)."""

import hashlib
import html as htmllib
import re
from functools import lru_cache

from harness import ingest
from harness.collector.structured import is_generic_email

EMAIL_IN_TEXT = re.compile(r"[^@\s]+@[^@\s]+\.[A-Za-z]{2,}")
PHONE_IN_TEXT = re.compile(r"\+?[0-9]{8,}")
# Placeholder text of site builders, not the company's own words
BOILERPLATE = re.compile(r"^(just another wordpress site|my wordpress blog|my blog|coming soon|under construction|"
                         r"website coming soon|welcome to (my|our) (new )?(site|website)|default description|"
                         r"lorem ipsum)", re.I)
TLD_COUNTRY = {"eg": "EG", "sa": "SA", "ae": "AE", "kw": "KW", "bh": "BH", "qa": "QA", "om": "OM", "jo": "JO"}
TARGET_COUNTRIES = ("EG", "SA", "AE", "KW")
# Search categories (harness/collector/keywords.yaml) as an industry label
CATEGORY_LABELS = {
    "building_materials": "Building Materials", "wood_timber": "Wood & Timber", "plastics_packaging": "Plastics & Packaging",
    "metals_steel": "Metals & Steel", "food_manufacturing": "Food Manufacturing", "agriculture": "Agriculture",
    "chemicals": "Chemicals", "electrical": "Electrical Equipment", "hvac": "HVAC & Refrigeration",
    "furniture": "Furniture & Interiors", "textiles": "Textiles & Garments", "automotive": "Automotive",
    "healthcare": "Medical Supplies & Equipment", "pharma": "Pharmaceuticals", "printing_paper": "Printing & Paper",
    "machinery_industrial": "Industrial Machinery", "oil_gas_energy": "Oil, Gas & Energy",
    "gifts_household": "Gifts & Household Goods", "electronics_hardware": "Electronics & IT Hardware",
    "safety_security": "Safety & Security", "construction": "Construction & Contracting", "logistics": "Logistics & Shipping",
    "it_services": "IT Services & Software", "marketing": "Marketing & Advertising", "real_estate": "Real Estate",
    "education_training": "Education & Training", "hospitality": "Hospitality & Catering",
    "professional_services": "Professional Services", "cleaning_maintenance": "Cleaning & Maintenance",
    "healthcare_services": "Healthcare Services",
}


def clean_desc(description, name):
    """The company's own words: 15-2000 characters, not only the name, no email or phone inside."""
    if description in (None, ""):
        return None
    text = re.sub(r"\s+", " ", str(description)).strip()
    if len(text) < 15 or text.lower() == str(name or "").strip().lower():
        return None
    if EMAIL_IN_TEXT.search(text) or PHONE_IN_TEXT.search(re.sub(r"[\s().-]", "", text)):
        return None
    if BOILERPLATE.search(text):
        return None
    return text[:2000]


def name_norm(name):
    return re.sub(r"[\W_]", "", str(name or "").lower())


def company_key(rec):
    if rec.get("domain"):
        return "d:" + rec["domain"] + "|" + (rec.get("country") or "")
    basis = name_norm(rec["company_name"]) + "|" + (rec.get("country") or "") + "|" + (rec.get("city") or "").lower()
    return "n:" + hashlib.md5(basis.encode("utf-8")).hexdigest()


def has_contact(rec):
    return bool(rec.get("phone") or rec.get("email"))


def data_level(rec):
    if has_contact(rec) and rec.get("industry") and rec.get("description"):
        return "gold"
    if has_contact(rec) and rec.get("industry"):
        return "silver"
    return "bronze"


def readiness(rec):
    if has_contact(rec) and rec.get("domain") and (rec.get("city") or rec.get("address") or rec.get("lat") is not None):
        return "high"
    return "medium" if has_contact(rec) else "seed"


def country_from_domain(domain):
    if not domain:
        return None
    return TLD_COUNTRY.get(domain.rsplit(".", 1)[-1])


def phone_country(phone):
    """EG/SA/AE/KW from a phone's country code (with or without +), "foreign" for an explicit other code
    (+91 ...), None when the number has no code."""
    text = str(phone or "").strip()
    if not text:
        return None
    text = re.split(r"\s*(?:/|,|;|\bor\b|\bext\b)", text)[0]
    explicit = text.startswith("+") or text.startswith("00")
    digits = re.sub(r"\D", "", text)
    if digits.startswith("00"):
        digits = digits[2:]
    for country in TARGET_COUNTRIES:
        code, lengths = ingest.PHONE_RULES[country]
        if digits.startswith(code) and len(digits) - len(code) in lengths:
            return country
    return "foreign" if explicit and len(digits) >= 8 else None


def discovery_country(raw):
    """(country, reason to drop). A company site found by search: its domain ending first (.eg .sa .ae .kw), then the
    country its page states, then its phone code, then the country of the search query. A site that is clearly
    outside EG/SA/AE/KW (a foreign phone code, page country or domain ending) is dropped."""
    tld = country_from_domain(ingest.clean_host(raw.get("website")))
    page_text = raw.get("country")
    page = ingest.clean_country(page_text)[0] if page_text else None
    by_phone = phone_country(raw.get("phone"))
    for candidate in (tld, page, by_phone):
        if candidate in TARGET_COUNTRIES:
            return candidate, None
    if by_phone == "foreign":
        return None, "outside EG/SA/AE/KW: phone " + str(raw.get("phone"))[:20]
    if page_text:
        return None, "outside EG/SA/AE/KW: page says " + str(page_text)[:30]
    if tld:
        return None, "outside EG/SA/AE/KW: domain ." + tld.lower()
    return raw.get("_country_hint"), None


@lru_cache(maxsize=1)
def category_words():
    """Category id -> the words of its terms (keywords.yaml), for the relevance check."""
    from harness.collector import discovery
    out = {}
    for category in discovery.load_keywords()["categories"]:
        words = set()
        for term in category.get("ar", []) + category.get("en", []):
            words.update(discovery.term_words(term))
        out[category["id"]] = sorted(words)
    return out


def category_industry(rec, category):
    """The search category as industry, only when the company's own name or description mentions one of its terms
    (an off-topic search result does not get the category)."""
    from harness.collector import discovery
    label = CATEGORY_LABELS.get(category)
    words = category_words().get(category)
    if not label or not words:
        return None
    text = {"title": rec.get("company_name"), "content": rec.get("description"), "url": rec.get("website")}
    return label if discovery.relevant(text, words) else None


def to_company(raw):
    """(company row or None, reasons). raw: contract field names + provenance keys."""
    raw = dict(raw)
    for field in ("company_name", "description", "address", "city", "industry"):
        if isinstance(raw.get(field), str):
            raw[field] = htmllib.unescape(raw[field])
    if "_country_hint" in raw:                       # a company site found by search (web_discovery)
        country, drop = discovery_country(raw)
        if drop:
            return None, [drop]
        if country:
            raw["country"] = country
    elif not raw.get("country") or not ingest.clean_country(raw.get("country"))[0]:
        guess = country_from_domain(ingest.clean_host(raw.get("website")))
        if guess:
            raw["country"] = guess
    rec, reasons, _warnings = ingest.clean_row(raw, ingest_now())
    if rec is None:
        return None, reasons
    rec["industry_source"] = "page" if rec.get("industry") else None
    if rec.get("email") and not is_generic_email(rec["email"]):
        rec["email"] = None                         # a named mailbox may be a person's (RULES.md rule 1)
    rec["description"] = clean_desc(rec.get("description"), rec.get("company_name"))
    if not rec.get("industry") and raw.get("_category_hint"):
        label = category_industry(rec, raw["_category_hint"])
        if label:
            rec["industry"], rec["industry_source"] = label, "search_category"
    rec["company_key"] = company_key(rec)
    rec["data_level"] = data_level(rec)
    rec["outreach_readiness"] = readiness(rec)
    return rec, []


def ingest_now():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
