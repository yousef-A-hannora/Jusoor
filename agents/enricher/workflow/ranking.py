"""Prioritize page attempts. These scores never count as verified evidence."""

import re
import unicodedata
from urllib.parse import parse_qsl, unquote, urlsplit

from agents.enricher.rules.identity import (
    CITY_ALIASES,
    clean_company_name,
    mentions_city,
    score_name_similarity,
)
from agents.enricher.rules.normalize import (
    normalize_domain,
    normalize_phone,
    phone_candidates,
)
from agents.enricher.rules.quality import channel, page_kind
from agents.enricher.rules.sources import (
    COUNTRY_NAMES,
    brand_domain,
    is_official_candidate,
    source_group,
)

SECTORS = (
    {"taxi", "taxis", "تاكسي"},
    {"airlines", "airline", "flights", "طيران"},
    {"dental", "dentist", "اسنان"},
    {"restaurant", "bakery", "cafe", "مطعم", "مخبز"},
)


def words(text):
    text = unicodedata.normalize("NFKC", text or "").casefold()
    text = re.sub(r"[\u064b-\u065f\u0640]", "", text).translate(
        str.maketrans("أإآى", "اااي")
    )
    return " ".join(re.findall(r"[^\W_]+", text))


def contains(text, phrase):
    return bool(phrase and f" {phrase} " in f" {text} ")


def page_key(url):
    parts = urlsplit(url)
    query = tuple(
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key.lower() not in {"msockid", "msclkid", "fbclid", "gclid"}
        and not key.lower().startswith("utm_")
    )
    return normalize_domain(url), parts.path.rstrip("/"), query


def field_score(url, title, missing):
    path = words(unquote(urlsplit(url).path) + " " + title)
    if re.search(r"\b(blog|news|careers|اخبار|وظائف)\b", path):
        return 10
    if missing & {"phone", "email", "address", "city"}:
        if re.search(r"\b(contact|contacts|get in touch|اتصل|تواصل)\b", path):
            return 100
        if re.search(r"\b(locations?|branches|find us|الفروع|فروعنا|مواقعنا)\b", path):
            return 85
    if re.search(r"\b(about|company|who we are|من نحن|عن الشركة)\b", path):
        return 90 if missing & {"industry", "description"} else 55
    return 65 if not urlsplit(url).path.strip("/") else 40


def score_candidate(c, url, title="", snippet=""):
    host = normalize_domain(url) or ""
    group = source_group(url)
    kind = "website"
    if group in {
        "facebook.com",
        "instagram.com",
        "linkedin.com",
        "x.com",
        "tiktok.com",
        "youtube.com",
    }:
        kind = "social"
    elif not is_official_candidate(url):
        kind = "directory" if group else "invalid"
    if c.v2:
        kind = channel(url)
    hint = c.ownership_hint(url)
    signals = {}
    if host and host == c.accepted_site:
        signals["accepted site"] = 80
    elif hint:
        signals[hint] = 35 if hint == "brand domain" else 40

    raw = f"{title} {snippet}"
    text = words(raw)
    country = c.job.country
    phone = normalize_phone(c.original.get("phone"), country)
    if phone and phone in phone_candidates(raw, country):
        signals["phone"] = 50
    name = words(clean_company_name(c.job.company_name.split("|")[0]))
    heading = words(clean_company_name(title))
    if contains(heading, name):
        signals["name"] = 30
    elif name and heading and score_name_similarity(name, heading) >= 75:
        signals["similar name"] = 20
    elif name and contains(text, name):
        signals["name in snippet"] = 15
    if c.job.city and mentions_city(c.job.city, raw):
        signals["city"] = 15
    elif c.job.city and any(mentions_city(names[0], raw) for names in CITY_ALIASES):
        signals["different city"] = -20
    address = words(str(c.original.get("address") or ""))
    if (
        len(address.split()) >= 3
        and address != words(c.job.city)
        and contains(text, address)
    ):
        signals["address"] = 15
    if contains(text, words(COUNTRY_NAMES.get(country, ""))) or host.endswith(
        "." + country.lower()
    ):
        signals["country"] = 10
    elif host.split(".")[-1].upper() in {"EG", "SA", "AE", "KW"}:
        signals["different market"] = -40
    industry = words(str(c.hint("industry") or ""))
    if contains(text, industry):
        signals["industry"] = 5
    elif heading and industry:
        expected = {
            i for i, terms in enumerate(SECTORS) if terms.intersection(industry.split())
        }
        found = {
            i for i, terms in enumerate(SECTORS) if terms.intersection(heading.split())
        }
        if expected and found and expected.isdisjoint(found):
            signals["different industry in title"] = -20
    # A competing brand in the heading is stronger than a passing mention in the snippet.
    brand = words(group.split(".")[0]).replace(" ", "")
    if (
        not hint
        and len(brand) >= 5
        and brand in heading.replace(" ", "")
        and not {"name", "similar name", "phone"}.intersection(signals)
        and brand not in name.replace(" ", "")
    ):
        signals["different brand in title"] = -60
    # A directory title or generic industry terms alone cannot establish a match.
    matched = (
        hint
        or host == c.accepted_site
        or any(
            key in signals
            for key in ("phone", "name", "similar name", "name in snippet")
        )
    )
    stored = source_group(c.original.get("domain") or c.original.get("website") or "")
    alternate = bool(stored and stored != group and host != c.accepted_site)
    corroborated = bool(
        {"phone", "address", "email domain", "social link"}.intersection(signals)
    )
    location_conflict = alternate and "different city" in signals and not corroborated
    # Keep raw contact observations, but exclude weak cross-company text from model input.
    alias_only = hint == "brand domain" and not brand_domain(host, c.job.company_name)
    allow_text = (
        not alternate
        or corroborated
        or (
            "city" in signals
            and bool({"name", "name in snippet"}.intersection(signals))
        )
    )
    score = min(100, max(0, sum(signals.values())))
    relevance = field_score(url, title, set(c.remaining()))
    if c.v2 and page_kind(url) in ("telephone", "utility"):
        decision = "non-content link"
    elif kind != "website":
        decision = "evidence only"
    elif location_conflict:
        decision = "alternate domain with conflicting city"
    elif alternate and alias_only and not corroborated:
        decision = "unconfirmed alias on alternate domain"
    elif not matched:
        decision = "no matching identifier"
    elif score < 35:
        decision = "low identity"
    else:
        decision = "eligible"
    components = {}
    if c.v2:
        quality = {"registry": 90, "map": 70, "social": 60, "directory": 40}.get(
            kind, 80 if hint else 50
        )
        novelty = 0 if url in c.visited else 50 if url in c.candidates else 100
        branch = (
            signals.get("different city", 0)
            + signals.get("different market", 0)
            + signals.get("city", 0)
        )
        cost = 1 if kind == "website" else 0
        components = dict(
            source_quality=quality,
            novelty=novelty,
            branch_consistency=branch,
            accessibility=c.dns_checks.get(host),
            estimated_cost=cost,
            expected_value=score * 2
            + relevance
            + quality / 4
            + novelty / 10
            + branch
            - cost,
        )
    return dict(
        **components,
        source_type=kind,
        identity_match_score=score,
        field_relevance_score=relevance,
        allow_snippet_text=allow_text,
        signals=signals,
        decision=decision,
    )


def priority(score):
    identity = score["identity_match_score"]
    tier = 3 if identity >= 80 else 2 if identity >= 55 else 1
    return (
        tier,
        score.get("expected_value", identity * 2 + score["field_relevance_score"]),
        identity,
    )


def rank_pages(c, urls, page_limit, allow_exploration=False):
    """Re-evaluate eligibility and missing fields after every action. Preserve order on ties."""
    best = None
    visited = {page_key(u) for u in c.visited}
    for url in urls:
        if page_key(url) in visited or not c.can_visit(url, page_limit):
            continue
        hint = c.ownership_hint(url)
        if not c.accepted_site and not hint and not allow_exploration:
            continue
        entries = c.candidates.get(url, [])
        scores = [score_candidate(c, url, title, snippet) for title, snippet in entries]
        if not scores:
            scores.append(score_candidate(c, url))
        eligible = [s for s in scores if s["decision"] == "eligible"]
        if not eligible:
            continue
        score = max(eligible, key=priority)
        # Unowned hits need post-fetch corroboration. Prefer ownership within a tier.
        tier, utility, identity = priority(score)
        order = tier, bool(hint), utility, identity
        if best is None or order > best[0]:
            best = order, url, score
    if best:
        _, url, c.selected_rank = best
        return url
    return None
