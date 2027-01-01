"""The profiler's extractor without an LLM: rules + the collector's keyword dictionary (22K trade terms).

Same interface and output schema as extractor.ProfileExtractor, so the next agent cannot tell the difference.
"""

import re
import urllib.parse

import yaml

from shared.config import COLLECTOR_DIR
from shared.schemas.output_schemas import CompanyProfileDraft, Evidence, Offering

KEYWORDS_FILE = COLLECTOR_DIR / "harness" / "collector" / "keywords.yaml"

CATEGORY_LABELS = {
    "building_materials": "Building Materials", "wood_timber": "Wood & Timber",
    "plastics_packaging": "Plastics & Packaging", "metals_steel": "Metals & Steel",
    "food_manufacturing": "Food Manufacturing", "agriculture": "Agriculture", "chemicals": "Chemicals",
    "electrical": "Electrical Equipment", "hvac": "HVAC & Refrigeration", "furniture": "Furniture & Interiors",
    "textiles": "Textiles & Garments", "automotive": "Automotive", "healthcare": "Medical Supplies & Equipment",
    "pharma": "Pharmaceuticals", "printing_paper": "Printing & Paper", "machinery_industrial": "Industrial Machinery",
    "oil_gas_energy": "Oil, Gas & Energy", "gifts_household": "Gifts & Household Goods",
    "electronics_hardware": "Electronics & IT Hardware", "safety_security": "Safety & Security",
    "construction": "Construction & Contracting", "logistics": "Logistics & Shipping",
    "it_services": "IT Services & Software", "marketing": "Marketing & Advertising", "real_estate": "Real Estate",
    "education_training": "Education & Training", "hospitality": "Hospitality & Catering",
    "professional_services": "Professional Services", "cleaning_maintenance": "Cleaning & Maintenance",
    "healthcare_services": "Healthcare Services",
}

# Who buys from a company of each category (English + Arabic words that appear in the collector's industry,
# name and description fields; the identifier searches with these).
BUYERS = {
    "building_materials": ["construction contractors", "real estate developers", "مقاولات", "تطوير عقاري", "interior fit-out"],
    "wood_timber": ["furniture manufacturers", "مصانع أثاث", "construction contractors", "مقاولات", "interior design", "packaging pallets"],
    "plastics_packaging": ["food manufacturers", "مصانع أغذية", "beverage factories", "pharmaceutical companies", "cosmetics", "detergents", "مستحضرات تجميل"],
    "metals_steel": ["construction contractors", "مقاولات", "steel fabrication", "industrial machinery", "automotive", "real estate developers"],
    "food_manufacturing": ["supermarkets", "hypermarkets", "restaurants", "hotels", "catering", "food distributors", "مطاعم", "فنادق"],
    "agriculture": ["food manufacturers", "مصانع أغذية", "exporters", "feed mills", "supermarkets", "food distributors"],
    "chemicals": ["factories", "مصانع", "cleaning companies", "water treatment", "paints", "plastics", "textiles", "agriculture"],
    "electrical": ["construction contractors", "electrical contractors", "مقاولات", "factories", "real estate developers", "hotels"],
    "hvac": ["construction contractors", "hotels", "hospitals", "malls", "real estate developers", "مقاولات", "مستشفيات"],
    "furniture": ["hotels", "offices", "schools", "hospitals", "real estate developers", "interior design", "فنادق", "مدارس"],
    "textiles": ["garment factories", "uniforms", "hotels", "hospitals", "retail stores", "مصانع ملابس"],
    "automotive": ["fleet operators", "logistics", "car rental", "transport companies", "شحن", "نقل"],
    "healthcare": ["hospitals", "clinics", "laboratories", "pharmacies", "مستشفيات", "عيادات"],
    "pharma": ["hospitals", "pharmacies", "clinics", "medical distributors", "مستشفيات", "صيدليات"],
    "printing_paper": ["marketing agencies", "schools", "restaurants", "retail", "packaging", "events"],
    "machinery_industrial": ["factories", "مصانع", "food manufacturers", "plastics factories", "construction", "oil and gas"],
    "oil_gas_energy": ["factories", "industrial", "logistics", "construction", "power plants", "مصانع"],
    "gifts_household": ["hotels", "restaurants", "corporate offices", "events", "retail stores", "فنادق"],
    "electronics_hardware": ["offices", "schools", "banks", "hotels", "IT companies", "retail"],
    "safety_security": ["factories", "construction contractors", "hotels", "malls", "oil and gas", "مقاولات"],
    "construction": ["real estate developers", "تطوير عقاري", "hotels", "factories", "government", "investment"],
    "logistics": ["importers", "exporters", "factories", "e-commerce", "distributors", "مستورد", "مصدر"],
    "it_services": ["banks", "hospitals", "schools", "retail", "logistics", "factories", "real estate"],
    "marketing": ["real estate developers", "restaurants", "clinics", "retail", "hotels", "schools"],
    "real_estate": ["investors", "corporate offices", "retail", "clinics", "schools"],
    "education_training": ["corporate offices", "factories", "banks", "hospitals", "companies"],
    "hospitality": ["corporate offices", "events", "factories", "schools", "hospitals"],
    "professional_services": ["factories", "trading companies", "startups", "real estate", "contractors"],
    "cleaning_maintenance": ["hotels", "hospitals", "malls", "offices", "schools", "factories", "فنادق", "مستشفيات"],
    "healthcare_services": ["corporate offices", "factories", "schools", "insurance", "hotels"],
}

# Buyers a client names itself ("we sell to hotels and hospitals"): searched first.
STATED_BUYERS = {
    "hotels": ["hotel", "فندق", "فنادق"], "hospitals": ["hospital", "مستشفى", "مستشفيات"],
    "clinics": ["clinic", "عيادة", "عيادات"], "restaurants": ["restaurant", "مطعم", "مطاعم"],
    "cleaning companies": ["cleaning compan", "شركات النظافة", "شركات نظافة"],
    "supermarkets": ["supermarket", "hypermarket", "سوبر ماركت"], "schools": ["school", "مدرسة", "مدارس"],
    "furniture manufacturers": ["furniture workshop", "furniture manufactur", "ورش الأثاث", "مصانع الأثاث"],
    "construction contractors": ["contractors", "مقاولين", "شركات المقاولات"],
    "food manufacturers": ["food producer", "food manufactur", "food compan", "مصانع الأغذية"],
    "beverage factories": ["beverage", "مشروبات"], "dairy": ["dairy", "ألبان"],
    "exporters": ["exporters", "مصدرين"], "factories": ["for factories", "للمصانع"],
    "offices": ["offices", "مكاتب"], "real estate developers": ["developers", "مطورين عقاريين"],
}

COUNTRY_WORDS = {
    "Egypt": ["egypt", "egyptian", "مصر", "القاهرة", "cairo", "alexandria", "الإسكندرية", "giza", "الجيزة", ".eg", "+20"],
    "Saudi Arabia": ["saudi", "ksa", "السعودية", "الرياض", "riyadh", "jeddah", "جدة", "dammam", "الدمام", ".sa", "+966"],
    "UAE": ["uae", "emirates", "الإمارات", "dubai", "دبي", "abu dhabi", "أبوظبي", "sharjah", "الشارقة", ".ae", "+971"],
    "Kuwait": ["kuwait", "الكويت", ".kw", "+965"],
}
REGION_WORDS = ["gcc", "gulf", "middle east", "mena", "الخليج", "الشرق الأوسط"]

# The model whose words the client uses most (weighted); English words are matched as whole words, so a buyer
# named in the text ("we supply contractors") does not make the client a contractor.
MODEL_RULES = [
    ("manufacturer", 1.5, ["factory", "factories", "manufacturer", "manufacturing", "manufacture", "manufactures",
                           "production", "produce", "produces", "plant", "مصنع", "نصنع", "تصنيع", "إنتاج"]),
    ("software", 1.0, ["software", "saas", "app development", "برمجيات"]),
    ("contractor", 1.0, ["contracting", "contractor", "مقاولات", "مقاول"]),
    ("distributor", 1.0, ["distributor", "distribution", "wholesale", "موزع", "توزيع", "بالجملة"]),
    ("trader", 1.0, ["trading", "trader", "import", "imports", "تجارة", "تاجر", "استيراد", "نستورد"]),
    ("service_provider", 0.6, ["services", "consulting", "consultancy", "agency", "خدمات", "استشارات", "وكالة"]),
]


def business_model(low):
    best, best_score = None, 0.0
    for model, weight, words in MODEL_RULES:
        score = weight * sum(term_hits(w, low) for w in words)
        if score > best_score:
            best, best_score = model, score
    return best


FOLD = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ة": "ه", "ى": "ي"})


def fold(text):
    return (text or "").lower().translate(FOLD)


def _url_host(url):
    candidate = (url or "").strip()
    if not candidate:
        return ""
    if "://" not in candidate:
        candidate = "https://" + candidate
    return (urllib.parse.urlparse(candidate).hostname or "").lower()


def load_dictionary():
    with open(KEYWORDS_FILE, encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def term_hits(term, text):
    t = fold(term)
    if t.isascii():
        return len(re.findall(r"(?<![a-z0-9])" + re.escape(t) + r"(s|es)?(?![a-z0-9])", text))
    return text.count(t)


class OfflineProfileExtractor:
    """Same interface as the team's ProfileExtractor (extract -> CompanyProfileDraft), without an LLM."""

    def __init__(self):
        self.dictionary = load_dictionary()

    async def extract(self, company_input, sources, previous_draft=None, clarifications=None):
        text = "\n".join(s.title + "\n" + s.text for s in sources)
        low = fold(text)
        scores = []
        for cat in self.dictionary["categories"]:
            hits = []
            for term in cat.get("ar", []) + cat.get("en", []):
                n = term_hits(term, low)
                if n:
                    hits.append((n, term))
            if hits:
                hits.sort(reverse=True)
                scores.append((sum(n for n, _ in hits), cat["id"], cat.get("forms", "goods"), hits))
        scores.sort(reverse=True)
        draft = CompanyProfileDraft(company_name=company_name(company_input, sources), confidence=0.5)
        if scores:
            _, top, forms, hits = scores[0]
            draft.primary_domain = CATEGORY_LABELS.get(top, top)
            draft.secondary_domains = [CATEGORY_LABELS.get(c, c) for _, c, _, _ in scores[1:3]]
            draft.stated_customers = [b for b, words in STATED_BUYERS.items() if any(fold(w) in low for w in words)]
            draft.target_buyer_segments = list(dict.fromkeys(draft.stated_customers + BUYERS.get(top, [])))
            kind = "product" if forms == "goods" else "service"
            for n, term in hits[:6]:
                draft.offerings.append(Offering(name=term, kind=kind, category=draft.primary_domain,
                                                description=term + " (" + str(n) + " mentions in the client's material)",
                                                evidence=evidence(term, sources)))
        draft.business_model = business_model(low)
        if draft.business_model is None and scores:
            draft.business_model = "manufacturer" if scores[0][2] == "goods" else "service_provider"
        counts = {c: sum(low.count(fold(w)) for w in words) for c, words in COUNTRY_WORDS.items()}
        found = [c for c, n in sorted(counts.items(), key=lambda kv: -kv[1]) if n]
        if company_input.website_url:
            host = _url_host(company_input.website_url)
            for c, words in COUNTRY_WORDS.items():
                if any(host.endswith(w) for w in words if w.startswith(".")) and c not in found:
                    found.insert(0, c)
        draft.country = found[0] if found else None
        draft.geography_served = found or []
        if any(w in low for w in REGION_WORDS):
            draft.geography_served = list(dict.fromkeys(draft.geography_served + list(COUNTRY_WORDS)))
        draft.languages = (["Arabic"] if re.search(r"[\u0600-\u06FF]", text) else []) + (
            ["English"] if re.search(r"[A-Za-z]{4,}", text) else [])
        draft.gaps = ["offline profile (no LLM): offerings are dictionary terms, buyers come from the category map"]
        for field in ("company_name", "primary_domain", "business_model", "offerings", "geography_served"):
            if not getattr(draft, field):
                draft.gaps.append(field + " not found")
        if clarifications:
            apply_answers(draft, clarifications)
        return draft


def company_name(company_input, sources):
    for s in sources:
        m = re.search(r"(?im)^\s*(?:company name|اسم الشركة)\s*[:：]\s*(.+)$", s.text)
        if m:
            return m.group(1).strip()[:120]
    for s in sources:
        if s.url.startswith("http") and s.title:
            parts = [p.strip() for p in re.split(r"\s[|\-–—:]\s", s.title) if p.strip()]
            generic = {"home", "home page", "welcome", "الرئيسية", "الصفحة الرئيسية"}
            parts = [p for p in parts if p.lower() not in generic]
            if parts:
                return min(parts, key=len)[:120]
    if company_input.website_url:
        host = _url_host(company_input.website_url).removeprefix("www.")
        return host.split(".")[0].replace("-", " ").title()
    return None


def evidence(term, sources):
    t = fold(term)
    for s in sources:
        i = fold(s.text).find(t)
        if i >= 0:
            return [Evidence(source_url=s.url, snippet=s.text[max(0, i - 80): i + 120].strip())]
    return []


def apply_answers(draft, answers):
    for field, value in answers.items():
        if field == "offerings":
            draft.offerings = [Offering(name=v.strip(), kind="product", description=v.strip(),
                                        category=draft.primary_domain or "") for v in value.split(",") if v.strip()]
        elif field == "geography_served":
            draft.geography_served = [v.strip() for v in value.split(",") if v.strip()]
        elif field == "business_model":
            draft.business_model = value if value in {m for m, _, _ in MODEL_RULES} or value == "other" else "other"
        elif field in ("company_name", "primary_domain", "country"):
            setattr(draft, field, str(value).strip())
