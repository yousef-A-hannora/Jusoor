"""Website eligibility, brand ownership and country checks."""

import re
from collections.abc import Iterable

from agents.enricher.rules.identity import clean_company_name
from agents.enricher.rules.normalize import (
    PHONE_RULES,
    normalize_domain,
    normalize_phone,
)

SKIP_OFFICIAL_HOSTS = {
    "google.com",
    "youtube.com",
    "wikipedia.org",
    "amazon.com",
    "amazon.ae",
    "amazon.sa",
    "amazon.eg",
    "noon.com",
    "apple.com",
    "microsoft.com",
    "bing.com",
    "duckduckgo.com",
    "yahoo.com",
    "reddit.com",
    "quora.com",
    "pinterest.com",
    "tiktok.com",
    "x.com",
    "twitter.com",
    "facebook.com",
    "instagram.com",
    "linkedin.com",
    "github.com",
    "medium.com",
    "wordpress.com",
    "blogspot.com",
    "tripadvisor.com",
    "booking.com",
    "glassdoor.com",
    "indeed.com",
    "bayt.com",
    "wuzzuf.net",
    "olx.com.eg",
    "dubizzle.com",
    "opensooq.com",
    "mapquest.com",
    "waze.com",
    "yelp.com",
    "trustpilot.com",
}


DIRECTORY_HOSTS = {
    "addarea.com",
    "near-place.com",
    "spmprofessionals.com",
    "dalil140.com",
    "egyfinder.net",
    "qassimfood.com",
    "bizmideast.com",
    "businessdirectorylists.com",
    "elmenus.com",
    "menuegypt.com",
    "contractors1000.com",
    "uaebusinessgate.ae",
    "dictionary.cambridge.org",
    "saudistudios.com",
    "kandal.sa",
    "tripadvisor.com",
    "tripadvisor.com.eg",
    "tripadvisor.com.au",
    "foursquare.com",
    "haraj.com.sa",
    "dubaipicks.top",
    "yalqa.com",
    "washokujob.com",
    "arablocal.com",
    "mapcarta.com",
    "findhealthclinics.org",
    "therapr.com",
    "citysearch.ae",
    "directmap.info",
    "wiktionary.org",
    "yello.ae",
    "yello.sa",
    "yello.eg",
    "yello.kw",
    "yellowpages.com.eg",
    "yellowpages.ae",
    "yellowpages.com.sa",
    "yellowpages.com",
    "zavis.ai",
    "kompass.com",
    "europages.co.uk",
    "europages.com",
    "dnb.com",
    "zoominfo.com",
    "rocketreach.co",
    "crunchbase.com",
    "bloomberg.com",
    "owler.com",
    "clutch.co",
    "goodfirms.co",
    "2gis.ae",
    "2gis.com",
    "hotfrog.com",
    "hotfrog.ae",
    "manta.com",
    "exporthub.com",
    "arabianlocal.com",
    "connect2middleeast.com",
    "egypt-business.com",
    "daleeli.com",
    "saudidir.com",
    "magicpin.com",
    "opencorpdata.com",
    "opendatalei.com",
    "restaurantguru.com",
    "britannica.com",
    "findinegypt.com",
    "reviewsaudi.com",
    "luxoregypthotels.com",
    "talabat.com",
    "factorya.net",
    "infobel.com",
    "mideastarchives.biz",
    "zhihu.com",
    "poki.com",
    "crazygames.com",
    "stackoverflow.com",
    "prixo.ai",
    "maps.yango.com",
    "masjid4all.com",
    "yandex.com",
    "daleli.sa",
    "lei-lookup.com",
    "cybo.com",
    "tripadvisor.in",
    "daleeeel.com",
    "kuwaitlocal.com",
    "enfsolar.com",
    "wanderlog.com",
    "dlilae.com",
    "drgalen.org",
    "arabsouqna.com",
    "arabay.online",
    "carwashesnearme.ae",
    "top-rated.online",
    "findglocal.com",
    "haiuae.com",
    "dubaicompanieslist.com",
    "fresha.com",
    "g.page",
    "kuwait.tl",
    "atliqsa.com",
    "emiratesbz.com",
    "wheree.com",
    "jooble.org",
    "pricena.com",
}
DIRECTORY_PATH_RE = re.compile(
    r"/(directory|listings?|companies|business-directory|yellowpages|hospitals|lei|maps/org|record|advertisements)/",
    re.I,
)


FOREIGN_SCRIPT_RE = re.compile(
    r"[\u0102\u0103\u0110\u0111\u0128\u0129\u0168\u0169\u01A0\u01A1\u01AF\u01B0"  # Vietnamese
    r"\u1EA0-\u1EF9"  # Vietnamese extended diacritics
    r"\u0400-\u04FF"  # Cyrillic
    r"\u4E00-\u9FFF"  # CJK
    r"\uAC00-\uD7AF"  # Hangul
    r"\u0E00-\u0E7F]"  # Thai
)


def has_foreign_script(text: str | None) -> bool:
    """True when text contains scripts unexpected for EG/SA/AE/KW (e.g. expired/hijacked Vietnamese domain)."""
    return bool(text and len(FOREIGN_SCRIPT_RE.findall(text)) >= 2)


COUNTRY_NAMES: dict[str, str] = {
    "EG": "Egypt",
    "SA": "Saudi Arabia",
    "AE": "UAE",
    "KW": "Kuwait",
    "BH": "Bahrain",
    "QA": "Qatar",
    "OM": "Oman",
    "JO": "Jordan",
}


def extract_bilingual_alias(company_name: str, titles: Iterable[str]) -> str | None:
    """Pull a Latin alias paired with an Arabic name in search titles/snippets (e.g. 'Tabla w Argileh طبلة وارجيلة')."""
    if not re.search(r"[\u0600-\u06FF]", company_name or ""):
        return None
    for text in titles:
        # Pattern: "<Latin 2-4 words> <Arabic>" or "<Arabic> <Latin 2-4 words>"
        m = re.search(
            r"([A-Za-z][A-Za-z0-9&.'\-]{1,}(?:\s+[A-Za-z][A-Za-z0-9&.'\-]{0,}){1,3})\s+[\u0600-\u06FF]", text
        )
        if m:
            alias = m.group(1).strip(" -|.,")
            low = alias.lower()
            if len(alias) >= 4 and not any(
                b in low
                for b in ("facebook", "restaurant", "menu", "review", "photos", "see ", "offers", "located")
            ):
                return alias
    return None


def phone_contradicts_country(phone: str | None, country: str | None) -> bool:
    """True when an explicit international phone code clearly belongs to a different country."""
    if not phone or not country:
        return False
    cc = country.upper()
    rule = PHONE_RULES.get(cc)
    if not rule:
        return False
    expected_code = rule[0]
    digits = re.sub(r"\D", "", str(phone))
    if not phone.startswith("+") or len(digits) < 9:
        return False
    return not digits.startswith(expected_code)


def source_group(url: str) -> str:
    """Group subdomains conservatively, including common regional second-level suffixes."""
    host = normalize_domain(url)
    if not host:
        return ""
    from agents.enricher.rules.urls import registered

    return registered(host)


def brand_domain(host: str, company_name: str, alias: str | None = None) -> bool:
    brand = source_group(host).split(".")[0].replace("-", "")
    for name in (company_name, alias):
        if name:
            # Keep meaningful final tokens (e.g. "Group") for exact brand matches.
            raw = re.sub(r"[^a-z0-9]", "", name.casefold())
            if len(brand) >= 6 and raw == brand and len(clean_company_name(name)) >= 4:
                return True
            compact = re.sub(r"[^a-z0-9]", "", clean_company_name(name))
            if (
                len(brand) >= 4
                and len(compact) >= 4
                and (
                    compact == brand
                    or compact.startswith(brand)
                    and len(brand) >= 0.6 * len(compact)
                    or brand.startswith(compact)
                    and brand[len(compact) :] in {"eg", "ae", "kw", "sa", "uae", "ksa"}
                )
            ):
                return True
    return False


def is_official_candidate(url: str) -> bool:
    domain = normalize_domain(url)
    if not domain:
        return False
    blocked = SKIP_OFFICIAL_HOSTS | DIRECTORY_HOSTS
    if any(domain == h or domain.endswith("." + h) for h in blocked):
        return False
    if DIRECTORY_PATH_RE.search(url):
        return False
    return True


def site_country_conflict(raw_phone: str | None, country: str) -> bool:
    phone = normalize_phone(raw_phone, country=country)
    return phone_contradicts_country(phone, country)
