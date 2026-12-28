"""Select one next action, then reconsider after observing its result."""
from typing import NamedTuple

from agents.enricher.rules.sources import COUNTRY_NAMES
from agents.enricher.workflow.context import CompanyContext


class Action(NamedTuple):
    kind: str
    target: str
    reason: str


def next_action(c: CompanyContext, query_limit: int, page_limit: int, llm: bool) -> Action | None:
    missing = set(c.remaining())
    if not missing:
        return None
    facts = c.facts()
    name = c.job.company_name.split("|")[0].strip()
    country = COUNTRY_NAMES.get(c.job.country, c.job.country)
    city = c.hint("city") or ""
    contact = facts.get("phone") or facts.get("email")
    need_contact = not contact and bool(missing & {"phone", "email"})
    needs_text = bool(missing & {"description", "industry", "city", "address"})
    budget = query_limit - len(c.queries) if not c.search_down else 0
    domain = c.mail_domain()
    sites = [(u, c.ownership_hint(u)) for u in c.sites if u not in c.visited]
    if not c.accepted_site and c.site_attempts < 2 and page_limit:
        for reason in ("known domain", "social link", "email domain", "brand domain"):
            for url, hint in sites:
                if hint == reason:
                    return Action("visit", url, reason)
    if c.accepted_site and len(c.visited) < page_limit and missing & {"phone", "email", "description"}:
        for url in c.links:
            if url not in c.visited:
                return Action("contact_page", url, "same-site evidence")

    # A second pass must have new, substantive evidence from a page.
    rich = any(m != "search_snippets" and len(t) >= 180 for _, t, m in c.sources)
    can_extract = llm and not c.extraction_count and needs_text and c.sources
    if llm and c.extraction_count == 1 and contact and missing & {"industry", "description"}:
        if follow_up_sources(c):
            return Action("extract", "", "new page evidence for promotion")
    if can_extract and (rich or len(c.sources) >= 3 and need_contact or contact and len(c.sources) >= 2):
        return Action("extract", "", "use current evidence before further discovery")
    # Spend at most one spare query before stopping at promotion.
    if (contact and missing & {"website", "domain"} and not c.accepted_site
            and page_limit and c.site_attempts < 2 and budget > 0
            and not missing & {"industry", "description"}
            and not any(step["reason"] == "official website" for step in c.trace)):
        if domain:
            query = f'site:{domain} "{name}"'
        else:
            query = f'"{c.alias or name}" {country} official website contact -site:facebook.com'
        if query not in c.queries:
            return Action("search", query, "official website")
    if contact and not (missing & {"industry", "description"}) and c.wanted and (
        "phone" in c.wanted or "email" in c.wanted
    ):
        return None

    if need_contact and not c.social_done and any(v.score >= 88 for v in c.facebook.values()):
        return Action("social", "", "reuse strong social candidate")

    if budget > 0 and (not c.accepted_site or need_contact):
        queries = []
        if domain and not c.accepted_site and c.site_attempts < 2:
            queries.append((f'site:{domain} "{name}"', "email domain"))
        phone = c.hint("phone")
        if phone and not contact:
            queries.append((f'"{phone}" "{name}" {country}', "check candidate phone"))
        if c.alias:
            queries.append((f'"{c.alias}" {city} {country}', "bilingual alias"))
        if not c.queries:
            queries.append((f'"{name}" "{city}" {country}' if city else f'"{name}" {country}', "initial identity"))
        industry = facts.get("industry")
        if industry and need_contact and not phone and not c.facebook:
            queries.append((f'"{name}" {city} {str(industry)[:55]} contact', "industry hint"))
        if not c.sources and not c.facebook:
            queries.append((f"{name} {city or country}", "broaden discovery"))
        for query, reason in queries:
            query = " ".join(query.split())
            if query not in c.queries:
                return Action("search", query, reason)

    if not c.social_done and (budget > 0 or c.facebook) and (
        need_contact or (not rich and missing & {"industry", "description"})
    ):
        return Action("social", "", "unresolved promotion fields")
    if budget > 0:
        label = c.alias or name
        location = " ".join(part for part in (city, country) if part)
        followups = []
        if missing & {"website", "domain"} and not c.accepted_site and page_limit and c.site_attempts < 2:
            followups.append((f'"{label}" {location} official website -site:facebook.com', "target website"))
        if missing & {"phone", "email"} and c.accepted_site:
            followups.append((f'site:{c.accepted_site} (contact OR "اتصل بنا")', "site contact"))
        if "phone" in missing:
            followups.append((f'"{label}" {location} (phone OR WhatsApp OR هاتف OR واتساب)', "target phone"))
        if "email" in missing:
            followups.append((f'"{label}" {location} (email OR بريد)', "target email"))
        for query, reason in followups:
            if query not in c.queries:
                return Action("search", query, reason)
    if can_extract:
        return Action("extract", "", "remaining semantic fields")
    return None


def follow_up_sources(c: CompanyContext):
    previous = {" ".join(t.split()).casefold() for _, t, _ in c.sources[:c.extracted_through]}
    return [(url, text, method) for url, text, method in c.sources[c.extracted_through:]
            if method != "search_snippets" and len(text.strip()) >= 100
            and " ".join(text.split()).casefold() not in previous]
