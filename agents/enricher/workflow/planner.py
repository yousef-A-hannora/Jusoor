"""Select one next action, then reconsider after observing its result."""

from typing import NamedTuple

from agents.enricher.rules.quality import CHANNEL_BUDGETS
from agents.enricher.rules.sources import (
    COUNTRY_NAMES,
    is_official_candidate,
)
from agents.enricher.workflow.context import CompanyContext
from agents.enricher.workflow.discovery import (
    alternatives,
    domains,
    long_name_queries,
    pivot,
    search_templates,
    signature,
)
from agents.enricher.workflow.ranking import rank_pages


class Action(NamedTuple):
    kind: str
    target: str
    reason: str


def next_action(
    c: CompanyContext, query_limit: int, page_limit: int, llm: bool
) -> Action | None:
    c.selected_rank = None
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
    pages_available = c.page_attempts < page_limit and c.max_pages_per_site > 0
    if (
        c.retry_url
        and not c.retry_used
        and c.can_visit(c.retry_url, page_limit, retry=True)
    ):
        return Action(
            "contact_page" if c.accepted_site else "visit",
            c.retry_url,
            "retry connect timeout",
        )
    can_add_domain = (
        pages_available and len(c.attempts_by_domain) < c.max_unique_domains
    )
    recovering = bool(c.site_attempts and not c.accepted_site)
    wants_site = not c.accepted_site and (
        recovering or bool(missing & {"website", "domain"})
    )
    if not c.accepted_site:
        explore = wants_site and c.exploratory_attempts < c.exploratory_limit
        target = rank_pages(c, c.sites, page_limit, explore)
        if target:
            return Action(
                "visit", target, c.ownership_hint(target) or "exploratory candidate"
            )
    if c.accepted_site and missing & {
        "phone",
        "email",
        "description",
        "industry",
        "address",
    }:
        target = rank_pages(c, c.links, page_limit)
        if target:
            return Action("contact_page", target, "same-site evidence")
    if (
        budget > 0
        and not c.queries
        and not contact
        and city
        and missing <= {"website", "domain"}
        and not c.sources
    ):
        return Action("search", f"{name} {city} {country}", "website by location")

    if c.v2:
        if (
            wants_site
            and can_add_domain
            and domain
            and c.ownership_hint("https://" + domain)
        ):
            target = rank_pages(c, ["https://" + domain], page_limit)
            if target:
                return Action("visit", target, "email domain")
        if (
            wants_site
            and can_add_domain
            and c.queries
            and c.generated < c.max_domains
            and c.qualification["independent_site_expected"] is not False
        ):
            for host in domains(name, c.job.country):
                if is_official_candidate(host) and rank_pages(
                    c, ["https://" + host], page_limit
                ):
                    return Action("visit", "https://" + host, "generated domain")
        if (
            not c.social_done
            and c.facebook
            and missing & {"website", "phone", "email"}
            and any(v.score >= 88 for v in c.facebook.values())
        ):
            return Action("social", "", "reuse strong social candidate")
        if budget > 0:
            action = targeted(c, name, city, country, missing)
            if action:
                return action
        if llm and needs_text and c.sources and not c.extraction_count:
            return Action("extract", "", "remaining semantic fields")
        return None
    if (
        budget > 0
        and pages_available
        and c.recovery_host
        and c.recovery_host not in c.skipped_hosts
    ):
        focus = (
            'contact OR "اتصل بنا"'
            if missing & {"phone", "email", "address"}
            else 'about OR "من نحن"'
        )
        query = f"site:{c.recovery_host} ({focus})"
        if query not in c.queries:
            return Action("search", query, "find alternate page")
    if budget > 0 and not c.accepted_site:
        prior = {signature(q) for q in c.queries}
        for query, reason in long_name_queries(c):
            if signature(query) not in prior:
                return Action("search", query, reason)

    # A second pass must have new, substantive evidence from a page.
    rich = any(m != "search_snippets" and len(t) >= 180 for _, t, m in c.sources)
    can_extract = llm and not c.extraction_count and needs_text and c.sources
    if (
        llm
        and c.extraction_count == 1
        and contact
        and missing & {"industry", "description"}
    ):
        if follow_up_sources(c):
            return Action("extract", "", "new page evidence for promotion")
    if can_extract and (
        rich or len(c.sources) >= 3 and need_contact or contact and len(c.sources) >= 2
    ):
        return Action("extract", "", "use current evidence before further discovery")
    if (
        wants_site
        and (c.queries or c.pages or c.original.get("email"))
        and can_add_domain
    ):
        if domain and (
            c.original.get("email")
            or any(e.method == "social" for e in c.observations.get("email", []))
        ):
            target = "https://" + domain
            if c.ownership_hint(target) and rank_pages(c, [target], page_limit):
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
        and can_add_domain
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
    if wants_site and can_add_domain and c.queries and c.generated < c.max_domains:
        for host in domains(name, c.job.country):
            target = "https://" + host
            if is_official_candidate(host) and rank_pages(c, [target], page_limit):
                return Action("visit", target, "generated domain")
    if (
        contact
        and not (missing & {"industry", "description"})
        and c.wanted
        and ("phone" in c.wanted or "email" in c.wanted)
    ):
        if budget > 0 and "email" in missing and c.original.get("domain"):
            host = c.accepted_site or c.original["domain"]
            query = f'site:{host} (contact OR "اتصل بنا")'
            if query not in c.queries:
                return Action("search", query, "site contact")
        return None

    if (
        need_contact
        and not c.social_done
        and any(v.score >= 88 for v in c.facebook.values())
    ):
        return Action("social", "", "reuse strong social candidate")

    if budget > 0 and (not c.accepted_site or need_contact):
        queries = []
        if c.alias and missing & {"phone", "email"}:
            location = city or country
            if "phone" in missing:
                queries.append(
                    (
                        f'"{c.alias}" {location} (phone OR WhatsApp OR هاتف)',
                        "alias phone",
                    )
                )
            if "email" in missing:
                queries.append(
                    (f'"{c.alias}" {location} (email OR بريد)', "alias email")
                )
        if domain and not c.accepted_site and can_add_domain:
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
            queries.append(
                (f"{name} {city} {str(industry)[:55]} contact", "industry hint")
            )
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
        if wants_site and can_add_domain:
            followups.append(
                (
                    f"{label} {location} official website -site:facebook.com",
                    "target website",
                )
            )
        if missing & {"phone", "email"} and c.accepted_site:
            followups.append(
                (f'site:{c.accepted_site} (contact OR "اتصل بنا")', "site contact")
            )
        if "phone" in missing:
            followups.append(
                (
                    f"{label} {location} (phone OR WhatsApp OR هاتف OR واتساب)",
                    "target phone",
                )
            )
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


def targeted(c, name, city, country, missing):
    """One bounded pass over distinct search objectives."""
    label = f"{c.alias or name} {city or country}"
    options = [("website", q, why) for q, why in long_name_queries(c)]
    options.append(("website", f"{name} {city or country}", "name and location"))
    if c.hint("phone"):
        options.append(("website", f"{c.hint('phone')} {name}", "phone pivot"))
    if c.accepted_site or c.recovery_host:
        host = c.accepted_site or c.recovery_host
        if missing & {"phone", "email", "address"}:
            options.append(
                ("website", f"site:{host} contact OR اتصل", "find alternate page")
            )
        if missing & {"description", "industry"}:
            options.append(("website", f"site:{host} about OR من نحن", "about page"))
    if c.qualification["independent_site_expected"] is False or any(
        s["scope"] in {"REGIONAL_BRANCH", "PARENT_COMPANY", "DIFFERENT_BRANCH"}
        for s in c.source_records
    ):
        options.append(
            (
                "website",
                f"{label} {country} branches locations",
                "parent branch directory",
            )
        )
    if not c.accepted_site:
        options.append(
            ("website", f"{name} {country} official website", "website rediscovery")
        )
    if missing & {"phone", "address", "email", "website"}:
        options.extend(
            [
                ("map", f"{label} site:google.com/maps", "map listing"),
                ("social", f"{label} site:facebook.com", "social links"),
                ("directory", f"{label} business directory phone", "listing contacts"),
                ("social", f"{label} site:instagram.com", "social contacts"),
            ]
        )
    for key, term in (
        ("email", "email contact"),
        ("phone", "phone WhatsApp"),
        ("description", "services about"),
    ):
        if key in missing:
            options.append(("website", f"{label} {term}", "target " + key))
    options.append(
        ("registry", f"{name} site:gov.{c.job.country.lower()}", "public registry")
    )
    prior = [set(signature(q.replace('"', "")).split()) for q in c.queries]
    for group, q, reason in options:
        q = " ".join(q.replace('"', "").split())
        terms = set(signature(q).split())
        if c.channel_queries.get(group, 0) >= CHANNEL_BUDGETS[group]:
            continue
        if any(len(terms & other) >= 0.94 * len(terms | other) for other in prior):
            if q not in c.queries:
                c.suppressed_queries.add(q)
            continue
        return Action("search", q, reason)
    return None


def follow_up_sources(c: CompanyContext):
    previous = {
        " ".join(t.split()).casefold() for _, t, _ in c.sources[: c.extracted_through]
    }
    return [
        (url, text, method)
        for url, text, method in c.sources[c.extracted_through :]
        if method != "search_snippets"
        and len(text.strip()) >= 100
        and " ".join(text.split()).casefold() not in previous
    ]
