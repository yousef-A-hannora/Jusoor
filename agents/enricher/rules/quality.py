"""Deterministic entity, source and grounding checks for the opt-in workflow."""

import re
from urllib.parse import unquote, urlsplit

from agents.enricher.rules.identity import CITY_ALIASES, is_hit_relevant, mentions_city
from agents.enricher.rules.normalize import normalize_domain
from agents.enricher.rules.sources import (
    COUNTRY_NAMES,
    is_official_candidate,
    source_group,
)
from agents.enricher.rules.taxonomy import normalize

ENTITY_PATTERNS = (
    ("government_facility", r"civil defen[cs]e|دفاع مدني|الدفاع المدني"),
    ("department", r"department|division|قسم|ادارة|مركز.*نقابة"),
    ("branch", r"branch|فرع"),
    ("government_organization", r"ministry|municipality|وزارة|بلدية"),
    ("professional_association", r"association|syndicate|جمعية|نقابة"),
    ("building", r"tower|building|residences|برج|عمارة"),
    (
        "educational_institution",
        r"school|college|university|training cent(?:er|re)|مدرسة|جامعة",
    ),
    ("individual_practice", r"dr|doctor|دكتور|عيادة"),
    ("parent_company", r"holding|holdings|القابضة"),
    ("independent_company", r"llc|ltd|inc|company|شركة|مؤسسة"),
)
CHANNEL_BUDGETS = {"social": 2, "map": 1, "directory": 1, "registry": 1, "website": 7}


def qualify(name):
    for kind, pattern in ENTITY_PATTERNS:
        match = re.search(rf"\b(?:{pattern})\b", normalize(name))
        if match:
            return dict(
                entity_type=kind,
                evidence=match.group(),
                independent_site_expected=kind
                not in {"department", "branch", "building", "government_facility"},
            )
    return dict(entity_type="unknown", evidence=None, independent_site_expected=None)


def channel(url):
    host = normalize_domain(url) or ""
    group = source_group(url)
    if group in {
        "facebook.com",
        "linkedin.com",
        "instagram.com",
        "youtube.com",
        "tiktok.com",
        "x.com",
        "twitter.com",
    }:
        return "social"
    if group in {
        "google.com",
        "yango.com",
        "mapy.com",
        "2gis.com",
        "openstreetmap.org",
    } or host.startswith("maps."):
        return "map"
    if re.search(r"(^|\.)gov(\.|$)", host):
        return "registry"
    if not is_official_candidate(url) or re.search(
        r"/(?:dir|listings?|business-directory|company)/[^/]+/", url
    ):
        return "directory"
    return "website"


def relationship(job, url, text, *, named=False, verified=False, conflict=False):
    if conflict:
        return "DIFFERENT_BRANCH"
    host = normalize_domain(url) or ""
    if named and host.split(".")[-1].upper() in set(COUNTRY_NAMES) - {job.country}:
        return "REGIONAL_BRANCH"
    if not named:
        return "UNKNOWN"
    if (
        job.city
        and not mentions_city(job.city, text)
        and any(mentions_city(g[0], text) for g in CITY_ALIASES)
    ):
        return "DIFFERENT_BRANCH"
    # Relationship language is a discovery hint. Never transfer a contact based on it.
    for pattern, kind in [
        (r"franchise of|امتياز تجاري", "FRANCHISE"),
        (r"subsidiary of|شركة تابعة", "SUBSIDIARY"),
        (r"parent company|الشركة الام", "PARENT_COMPANY"),
    ]:
        if re.search(pattern, normalize(text)):
            return kind
    return "SAME_ENTITY" if verified else "SAME_BRAND"


def listing_scope(job, url, title, text):
    visible = title + " " + text
    named = is_hit_relevant(job.company_name, title, text)
    relation = relationship(job, url, visible, named=named)
    if not named:
        return "UNKNOWN"
    if relation == "SAME_BRAND" and job.city and mentions_city(job.city, visible):
        return "SAME_ENTITY"
    return relation


def origin_key(url, text):
    # Exact syndicated text collapses across publishers. Same registrable host is also checked.
    body = normalize(re.sub(r"https?://\S+", "", text))
    return body if len(body.split()) >= 5 else source_group(url)


def page_kind(url, label=""):
    scheme = urlsplit(url).scheme.lower()
    if scheme in ("mailto", "tel", "whatsapp"):
        return {"mailto": "email", "tel": "telephone", "whatsapp": "whatsapp"}[scheme]
    if urlsplit(url).hostname in {"wa.me", "api.whatsapp.com", "whatsapp.com"}:
        return "whatsapp"
    path = normalize(unquote(urlsplit(url).path))
    if re.search(
        r"\b(search|checkout|cart|login|signin|register|بحث|السلة|الدفع|تسجيل الدخول)\b",
        path,
    ):
        return "utility"
    if re.fullmatch(r"\d{7,15}", path):
        return "telephone"
    text = path + " " + normalize(label)
    for kind, pattern in (
        ("contact", r"contacts?|get in touch|اتصل|تواصل"),
        ("branch", r"locations?|branch(?:es)?|الفروع|فروعنا|مواقعنا"),
        ("about", r"about|who we are|company|من نحن|عن الشركة"),
    ):
        if re.search(rf"\b(?:{pattern})\b", text):
            return kind
    return "other"


def supported_claims(description, evidence):
    """Verbatim support in an observed source. A generated value is never a source."""
    claims = []
    for part in re.split(r"(?<=[.!?؟])\s+|[؛;\n]+", description or ""):
        part = part.strip()
        if not part:
            continue
        # Keep punctuation and negations. A fragment must not cut through a word.
        pattern = r"(?<!\w)" + re.escape(" ".join(part.split())) + r"(?!\w)"
        ids = []
        for e in evidence:
            text = " ".join((e.get("supporting_text") or "").split())
            if not text or e.get("source_type") in ("llm", "generated"):
                continue
            for match in re.finditer(pattern, text, re.I):
                prefix = re.split(r"[.!?؛؟]", text[: match.start()])[-1]
                if not re.search(
                    r"\b(?:not|never|without|no|لا|لم|ليس|غير)\b", prefix, re.I
                ):
                    ids.append(e["id"])
                    break
        claims.append(dict(claim=part, evidence_ids=ids, supported=bool(ids)))
    return claims
