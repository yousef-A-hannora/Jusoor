"""Bounded search alternatives. A generated name, handle or DNS record is never proof."""

import re
import unicodedata
from urllib.parse import urlsplit

from agents.enricher.integrations.social import transliterate_en_to_ar
from agents.enricher.rules.identity import CITY_ALIASES, significant_tokens
from agents.enricher.rules.sources import COUNTRY_NAMES
from agents.enricher.rules.verification import phone_info

MARKETS = {
    "EG": ("مصر", "com.eg"),
    "SA": ("السعودية", "com.sa"),
    "AE": ("الإمارات", "ae"),
    "KW": ("الكويت", "com.kw"),
    "QA": ("قطر", "com.qa"),
    "JO": ("الأردن", "com.jo"),
    "BH": ("البحرين", "com.bh"),
    "OM": ("عمان", "com.om"),
}
SECTORS = [
    ({"travel", "tour", "tours", "tourism", "سياحة"}, "Travel", "للسياحة"),
    ({"carpentry", "joinery", "نجارة"}, "Joinery", "للنجارة"),
    ({"food", "foods", "أغذية"}, "Food", "للأغذية"),
]


def forms(name, country):
    original = " ".join(unicodedata.normalize("NFKC", name).replace('"', " ").split())
    base = re.sub(r"(?i)(?:[ ,.-]+(?:l\.?l\.?c|ltd|inc|corp|wll|ش\.م\.م)\.?)+$", "", original) or original
    core = (
        re.sub(
            r"(?i)[ -]+(?:"
            + re.escape(country)
            + r"|"
            + {"AE": "UAE", "SA": "KSA"}.get(country, country)
            + r")$",
            "",
            base,
        )
        or base
    )
    split = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", core.replace("-", " "))
    split = re.sub(r"[\u064b-\u065f\u0640]", "", split).translate(str.maketrans("أإآى", "اااي"))
    return original, base, core, " ".join(split.split())


def signature(text):
    if text.startswith('"'):
        return "exact " + text.casefold()
    return " ".join(re.sub(r"[^\w\u0600-\u06ff]+", " ", text.casefold()).split())


def alternatives(c):
    country = c.job.country
    market = COUNTRY_NAMES.get(country, country)
    city = (c.hint("city") or "").lower()
    city_alt = next((s for group in CITY_ALIASES if city in group for s in group if s != city), city)
    raw, base, core, split = forms(c.job.company_name.split("|")[0], country)
    if not split:
        return
    if raw != split:
        yield f"{split} {market}"
        yield f"{core} {city_alt}"
    if city_alt != city:
        yield f"{base} {city_alt}"
    ar = transliterate_en_to_ar(split) or split
    tokens = set((split + " " + str(c.hint("industry") or "")).casefold().split())
    for hints, en, local in SECTORS:
        if hints & tokens:
            yield f"{split} {en} {market}"
            yield f"{ar} {local}"
    yield f"{ar} {MARKETS.get(country, (market, ''))[0]}"
    folded = re.sub(r"([a-z])\1+", r"\1", split, flags=re.I)
    if folded != split:
        yield f"{folded} {market}"
    yield core
    if "-" in raw or raw != split:
        yield f'"{raw}"'


def search_templates(c):
    """Build discovery queries from the business details currently available."""
    country = c.job.country
    name, _, _, _ = forms((c.alias or c.job.company_name).split("|")[0], country)
    city = c.hint("city")
    location = city or COUNTRY_NAMES.get(country, country)
    yield f'"{name}" {location}', "exact business name"
    yield f'"{name}" {location} contact', "business contact"
    yield f'"{name}" {location} phone email', "business phone and email"
    yield f"{name} site:linkedin.com", "LinkedIn discovery"
    yield f'"{name}" {location} licence', "business licence"
    industry = c.hint("industry")
    if industry:
        address = str(c.hint("address") or "").replace('"', "")[:80]
        area = f'"{address}" ' if address else ""
        yield f"{str(industry)[:55]} {area}{location}", "industry and location"
    local_name = transliterate_en_to_ar(name)
    if local_name:
        local_location = transliterate_en_to_ar(city) if city else None
        yield f"{local_name} {local_location or MARKETS.get(country, (location, ''))[0]}", "Arabic variant"
    guesses = domains(name, country)
    if guesses and set(c.remaining()) & {"website", "domain"}:
        yield f'"{guesses[0]}" {location}', "domain guess"


def domains(name, country):
    raw, base, core, split = forms(name, country)
    if country not in MARKETS:
        return []
    slim = lambda s: re.sub("[^a-z0-9]", "", s.casefold())
    brand = slim(core)
    if (
        len(brand) < 6
        or len(brand) > 52
        or not significant_tokens(core)
        - {
            "company",
            "trading",
            "services",
            "international",
            "group",
            "business",
            "general",
            "store",
            "shop",
            "hotel",
            "restaurant",
        }
    ):
        return []
    dashed = re.sub("[^a-z0-9]+", "-", base.lower()).strip("-")
    local = MARKETS[country][1]
    order = [
        brand + "." + local,
        dashed + ".com",
        slim(base) + ".com",
        brand + "." + country.lower(),
        brand + ".com",
    ]
    if base != core:
        order = order[1:3] + order[:1] + order[3:]
    return list(dict.fromkeys(order))


def pivot(c):
    name = c.job.company_name.split("|")[0].strip()
    phone = c.hint("phone")
    if phone:
        info = phone_info(phone, c.job.country)
        if info["valid"] and not info.get("country_review"):
            yield f'"{info["value"]}" {name}', "phone pivot"
            local = re.sub(r"\D", "", info["national"])
            if len(local) >= 8:
                yield f'"{local}" {COUNTRY_NAMES.get(c.job.country, c.job.country)}', "local phone pivot"
    for url, _, kind in c.sources:
        if kind == "social":
            handle = urlsplit(url).path.strip("/").split("/")[0]
            if re.fullmatch(r"[a-zA-Z][\w.]{6,40}", handle) and handle.lower() not in {
                "profile.php",
                "facebook",
                "business",
            }:
                yield f"{handle} -site:facebook.com", "social handle pivot"
    address = c.hint("address")
    if address and len(address.split()) >= 3 and any(ch.isdigit() for ch in address):
        yield f"{name} {' '.join(address.split()[:7])}", "address pivot"
