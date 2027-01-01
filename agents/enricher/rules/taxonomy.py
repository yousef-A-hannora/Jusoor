"""Small bilingual activity vocabulary. Never infer a specific leaf from a broad tag."""

import re
import unicodedata
from functools import lru_cache

# ID -> parent, label, equivalents. Aliases describe activities, never named entities.
CATEGORIES = {
    "retail": (None, "Retail", "shopping|retailer|تجارة التجزئة"),
    "jewelry_store": (
        "retail",
        "Jewelry Store",
        "jewellery store|jewelry shop|jeweler|jeweller|jewellery boutique|jewelry boutique|jewelry retailer|jewelry retail|محل مجوهرات|بيع المجوهرات",
    ),
    "jewelry_manufacturing": (
        "manufacturing",
        "Jewelry Manufacturing",
        "jewelry factory|jewellery manufacturing|تصنيع المجوهرات",
    ),
    "manufacturing": (None, "Manufacturing", "manufacturers|تصنيع"),
    "bookstore": (
        "retail",
        "Bookstore",
        "books|book shop|book store|بيع الكتب|مكتبة لبيع الكتب",
    ),
    "wholesale": (
        None,
        "Wholesale",
        "wholesaler|wholesale trade|wholesalers|تجارة الجملة|بيع بالجملة",
    ),
    "food_wholesale": (
        "wholesale",
        "Food Wholesale",
        "food wholesaler|foodstuff wholesale|foodstuff wholesaler|تجارة المواد الغذائية بالجملة",
    ),
    "transport": (
        None,
        "Travel and Transportation",
        "transportation|transport services|نقل|النقل",
    ),
    "passenger_transport": (
        "transport",
        "Passenger Transportation",
        "limousine|taxi|chauffeur|نقل الركاب|ليموزين",
    ),
    "transport_technology": (
        "technology",
        "Transportation Technology",
        "smart mobility|تكنولوجيا النقل",
    ),
    "technology": (
        None,
        "Technology",
        "it service|information technology|تقنية المعلومات",
    ),
    "tourism": (None, "Tourism", "سياحة|السياحة"),
    "travel_agency": (
        "tourism",
        "Travel Agency",
        "travel agent|travel agencies|وكالة سفر|وكالة سياحة|مكتب سفريات",
    ),
    "tour_operator": (
        "tourism",
        "Tour Operator",
        "tour operators|منظم رحلات|تنظيم الرحلات",
    ),
    "hotel": ("tourism", "Hotel", "hotels|فندق"),
    "construction": (
        None,
        "Construction",
        "building or construction service|construction services|مقاولات|البناء",
    ),
    "pool_construction": (
        "construction",
        "Swimming Pool Construction",
        "swimming pool builder|pool construction|انشاء حمامات السباحة",
    ),
    "carpentry": ("construction", "Carpentry", "joinery|carpenter|نجارة|النجارة"),
    "health": (None, "Healthcare", "health and medicine|رعاية صحية"),
    "dental_clinic": (
        "health",
        "Dental Clinic",
        "dentist|dental practice|طب الأسنان|عيادة أسنان|عيادة الاسنان",
    ),
    "hospital": ("health", "Hospital", "مستشفى"),
    "pharmacy": ("health", "Pharmacy", "chemist|صيدلية"),
    "education": (None, "Education", "تعليم"),
    "preschool": (
        "education",
        "Preschool",
        "early childhood education|kindergarten|nursery school|روضة أطفال|حضانة أطفال",
    ),
    "food_service": (None, "Food Service", "مطاعم"),
    "restaurant": ("food_service", "Restaurant", "مطعم"),
    "cafe": ("food_service", "Cafe", "coffee shop|مقهى"),
    "bakery": ("food_service", "Bakery", "مخبز"),
    "real_estate_agency": (
        None,
        "Real Estate Agency",
        "estate agent|real estate brokerage|وساطة عقارية",
    ),
    "supermarket": ("retail", "Supermarket", "سوبر ماركت"),
    "clothing_store": ("retail", "Clothing Store", "clothes|متجر ملابس"),
    "beauty_salon": (None, "Beauty Salon", "hair salon|صالون تجميل"),
}


def normalize(value):
    text = unicodedata.normalize("NFKD", str(value or "").casefold())
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.translate(str.maketrans("أإآى", "اااي")).replace("jewellery", "jewelry")
    return " ".join(re.findall(r"[^\W_]+", text))


ALIASES = {
    normalize(alias): key
    for key, (_, label, names) in CATEGORIES.items()
    for alias in [key, label, *names.split("|")]
}


def parents(key):
    result = set()
    while key in CATEGORIES:
        key = CATEGORIES[key][0]
        if key:
            result.add(key)
    return result


@lru_cache(maxsize=8192)
def classify(value):
    raw = str(value or "").strip()
    if "=" in raw and raw.partition("=")[0].lower() not in {
        "shop",
        "amenity",
        "craft",
        "tourism",
        "healthcare",
        "office",
        "industrial",
        "leisure",
    }:
        return None
    text = normalize(re.split("[>=]", raw)[-1])
    if text in ALIASES:
        return ALIASES[text]
    if re.search(r"\b(no|not|unrelated|except|without|غير|ليس)\b", text):
        return None
    # Avoid forcing the nearest sibling when the label describes multiple activities.
    matches = {
        k
        for name, k in ALIASES.items()
        if len(name) >= 4 and f" {name} " in f" {text} "
    }
    leaves = matches.difference(*(parents(k) for k in matches))
    return next(iter(leaves)) if len(leaves) == 1 else None


def industry_result(value, ids):
    key = classify(value)
    return dict(
        industry_id=key,
        industry_label=CATEGORIES[key][1] if key else None,
        industry_description=value,
        confidence=(0.95 if normalize(value) in ALIASES else 0.8) if key else 0,
        evidence_ids=ids,
    )


def agreement(reference, predicted):
    a, b = classify(reference), classify(predicted)
    if not predicted:
        return "missing"
    if not a or not b:
        return "unmapped"
    if a == b:
        return "canonical"
    if a in parents(b):
        return "more_specific"
    if b in parents(a):
        return "broader"
    if parents(a) & parents(b):
        return "sibling"
    return "different"
