"""Select one next action, then reconsider after observing its result."""

from typing import NamedTuple

from agents.enricher.rules.sources import (
    COUNTRY_NAMES,
    is_official_candidate,
    source_group,
)
from agents.enricher.workflow.context import CompanyContext
from agents.enricher.workflow.discovery import alternatives, domains, pivot, search_templates, signature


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
    sites = [
        (u, c.ownership_hint(u)) for u in c.sites if u not in c.visited and source_group(u) not in c.rejected
    ]
    if not c.accepted_site and c.site_attempts < min(2, page_limit):
        for reason in ("known domain", "social link", "email domain", "brand domain"):
            for url, hint in sites:
                if hint == reason:
                    return Action("visit", url, reason)
    if (
        not c.accepted_site
        and missing & {"website", "domain"}
        and len(c.visited) < page_limit
        and c.exploratory_attempts < c.exploratory_limit
    ):
        options = [
            url for url, hint in sites
            if not hint and url in c.exploratory_scores and c.exploratory_scores[url][0] >= 45
        ]
        if options:
            url = min(options, key=lambda u: (-c.exploratory_scores[u][0], c.exploratory_scores[u][1]))
            return Action("visit", url, "exploratory candidate")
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
    wants_site = bool(missing & {"website", "domain"}) and not c.accepted_site and bool(page_limit)
    if (
        wants_site
        and (c.queries or c.pages or c.original.get("email"))
        and c.site_attempts < min(page_limit, 2)
    ):
        if domain and (
            c.original.get("email") or any(e.method == "social" for e in c.observations.get("email", []))
        ):
            target = "https://" + domain
            if target not in c.visited and domain not in c.rejected and c.ownership_hint(target):
                return Action("visit", target, "email domain")
        if budget and (c.pages or c.hint("address")):
            for query, reason in pivot(c):
                if query not in c.queries:
                    return Action("search", query, reason)
    # Spend at most one spare query before stopping at promotion.
    if (
        contact
        and missing & {"website", "domain"}
        and not c.accepted_site
        and page_limit
        and c.site_attempts < 2
        and budget > 0
        and not missing & {"industry", "description"}
        and not any(step["reason"] == "official website" for step in c.trace)
    ):
        if domain:
            query = f"site:{domain} {name}"
        else:
            query = f"{c.alias or name} {country} official website contact -site:facebook.com"
        if query not in c.queries:
            return Action("search", query, "official website")
    if (
        contact
        and not (missing & {"industry", "description"})
        and c.wanted
        and ("phone" in c.wanted or "email" in c.wanted)
    ):
        return None

    if need_contact and not c.social_done and any(v.score >= 88 for v in c.facebook.values()):
        return Action("social", "", "reuse strong social candidate")

    if budget > 0 and (not c.accepted_site or need_contact):
        queries = []
        if c.alias and missing & {"phone", "email"}:
            location = city or country
            if "phone" in missing:
                queries.append((f'"{c.alias}" {location} (phone OR WhatsApp OR هاتف)', "alias phone"))
            if "email" in missing:
                queries.append((f'"{c.alias}" {location} (email OR بريد)', "alias email"))
        if domain and not c.accepted_site and c.site_attempts < 2:
            queries.append((f"site:{domain} {name}", "email domain"))
        phone = c.hint("phone")
        if phone and not contact:
            queries.append((f'"{phone}" {name} {country}', "check candidate phone"))
        if c.alias:
            queries.append((f"{c.alias} {city} {country}", "bilingual alias"))
        if not c.queries:
            queries.append(next(search_templates(c)))
        industry = facts.get("industry")
        if industry and need_contact and not phone and not c.facebook:
            queries.append((f"{name} {city} {str(industry)[:55]} contact", "industry hint"))
        if not c.sources and not c.facebook:
            queries.append((f"{name} {city or country}", "broaden discovery"))
        if c.queries and not c.sources and not c.facebook:
            previous = {signature(q) for q in c.queries}
            variants = [q for q in alternatives(c) if signature(q) not in previous]
            if variants and len(c.queries) < 2:
                queries.insert(0, (variants[0], "reformulate name"))
        for query, reason in queries:
            query = " ".join(query.split())
            if query not in c.queries:
                return Action("search", query, reason)

    if wants_site and c.queries and c.generated < c.max_domains and c.site_attempts < min(page_limit, 2):
        for host in domains(name, c.job.country):
            if host not in c.rejected and "https://" + host not in c.visited and is_official_candidate(host):
                return Action("visit", "https://" + host, "generated domain")
    if (
        not c.social_done
        and (budget > 0 or c.facebook)
        and (need_contact or (not rich and missing & {"industry", "description"}))
    ):
        return Action("social", "", "unresolved promotion fields")
    if budget > 0:
        label = c.alias or name
        location = " ".join(part for part in (city, country) if part)
        followups = []
        if missing & {"website", "domain"} and not c.accepted_site and page_limit and c.site_attempts < 2:
            followups.append((f"{label} {location} official website -site:facebook.com", "target website"))
        if missing & {"phone", "email"} and c.accepted_site:
            followups.append((f'site:{c.accepted_site} (contact OR "اتصل بنا")', "site contact"))
        if "phone" in missing:
            followups.append((f"{label} {location} (phone OR WhatsApp OR هاتف OR واتساب)", "target phone"))
        if "email" in missing:
            followups.append((f"{label} {location} (email OR بريد)", "target email"))
        for query, reason in followups:
            if query not in c.queries:
                return Action("search", query, reason)
        prior = {signature(q) for q in c.queries}
        for query, reason in search_templates(c):
            if signature(query) not in prior:
                return Action("search", query, reason)
    if budget > 0 and not c.sources and not c.facebook and len(c.queries) < 8:
        prior = {signature(q) for q in c.queries}
        for query in alternatives(c):
            if signature(query) not in prior:
                return Action("search", query, "alternate spelling")
    if can_extract:
        return Action("extract", "", "remaining semantic fields")
    return None


def follow_up_sources(c: CompanyContext):
    previous = {" ".join(t.split()).casefold() for _, t, _ in c.sources[: c.extracted_through]}
    return [
        (url, text, method)
        for url, text, method in c.sources[c.extracted_through :]
        if method != "search_snippets"
        and len(text.strip()) >= 100
        and " ".join(text.split()).casefold() not in previous
    ]
