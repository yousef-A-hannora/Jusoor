"""Progressive enrichment with shared search, extraction and writing tools."""

import re
import time
from dataclasses import asdict
from urllib.parse import urlsplit

from agents.enricher.integrations.fetcher import PoliteFetcher
from agents.enricher.integrations.search import SearxngSearchTool
from agents.enricher.integrations.social import (
    SKIP_FB_PATHS,
    FacebookLookupTool,
    SocialCandidate,
)
from agents.enricher.integrations.transport import preflight
from agents.enricher.rules.identity import (
    clean_company_name,
    head_office_legal_name,
    is_hit_relevant,
    mentions_city,
    score_name_similarity,
    verify_identity,
)
from agents.enricher.rules.normalize import (
    compute_data_level,
    extract_contacts_from_text,
    normalize_domain,
    normalize_phone,
    normalize_website,
    phone_candidates,
    squash_for_match,
)
from agents.enricher.rules.quality import (
    channel,
    listing_scope,
    page_kind,
    relationship,
)
from agents.enricher.rules.sources import (
    extract_bilingual_alias,
    has_foreign_script,
    is_official_candidate,
    phone_contradicts_country,
    site_country_conflict,
    source_group,
)
from agents.enricher.rules.taxonomy import industry_result, normalize
from agents.enricher.rules.urls import resolve
from agents.enricher.rules.verification import decide
from agents.enricher.runtime.writer import DryRunWriter, ResultWriter
from agents.enricher.workflow.context import CompanyContext
from agents.enricher.workflow.extractor import LLMFieldExtractor
from agents.enricher.workflow.lifecycle import lifecycle
from agents.enricher.workflow.planner import Action, follow_up_sources, next_action
from agents.enricher.workflow.ranking import score_candidate
from shared.schemas.enrichment_schemas import (
    EnrichmentJob,
    EnrichmentResult,
    FieldEvidence,
)


class AdaptivePipeline:
    """Choose the next action from verified fields, hints and remaining budget."""

    def __init__(
        self,
        *,
        search_tool: SearxngSearchTool,
        fetcher: PoliteFetcher,
        social_tool: FacebookLookupTool,
        extractor: LLMFieldExtractor,
        writer: ResultWriter | None = None,
        max_pages_per_site: int = 3,
        max_unique_domains: int = 3,
        max_page_attempts: int = 6,
        max_queries_per_lead: int = 12,
        max_domains: int = 0,
        max_seconds: float = 150,
        max_stale: int = 6,
        min_site_score: float = 0.82,
        exploratory_limit: int = 0,
        reliability_v2=False,
        dns_preflight=False,
        deferred=None,
    ):
        self.v2 = reliability_v2
        self.dns_preflight = dns_preflight
        self.deferred = deferred
        self.max_domains = min(3, max(0, max_domains))
        self.max_seconds = max_seconds
        self.max_stale = max_stale
        self.min_site_score = min_site_score
        self.exploratory_limit = min(5, max(0, exploratory_limit))
        self.search_tool = search_tool
        self.fetcher = fetcher
        self.social_tool = social_tool
        self.extractor = extractor
        self.writer = writer or DryRunWriter()
        self.max_pages_per_site = max(0, max_pages_per_site)
        self.max_unique_domains = max(0, max_unique_domains)
        self.max_page_attempts = max(0, max_page_attempts)
        self.max_queries_per_lead = max(0, max_queries_per_lead)

    def _record_candidate(self, c, hit, position=None):
        link = resolve(hit.url, provider=hit.engine)
        record = dict(hit.provenance) if hit.provenance else asdict(link)
        c.urls.append(record)
        url = link.canonical_url
        if not url:
            return None
        score = score_candidate(c, url, hit.title, hit.snippet)
        record["ranking"] = score
        if c.v2:
            record.update(
                query=c.queries[-1] if position else None,
                position=position,
                title=hit.title,
                snippet=hit.snippet,
                canonical_url=url,
                scope=listing_scope(c.job, url, hit.title, hit.snippet),
            )
        if score["source_type"] == "website":
            entries = c.candidates.setdefault(url, [])
            entry = (hit.title, hit.snippet)
            if entry not in entries:
                entries.append(entry)
            if score["decision"] == "eligible" or is_hit_relevant(
                c.job.company_name, hit.title, hit.snippet
            ):
                c.offer_site(url)
        return link, score

    def _search(self, c: CompanyContext, query: str):
        c.queries.append(query)
        response = self.search_tool.search(query)
        c.cache_hit = response.cached
        c.urls.extend(response.unresolved)
        if response.engine_errors:
            c.notes.append("engine_errors:" + str(response.engine_errors)[:200])
        if response.unavailable:
            c.search_down = True
            c.notes.append("search_unavailable")
            return
        name = c.job.company_name
        known_phone = normalize_phone(c.original.get("phone"), c.job.country)
        listing_name = clean_company_name(name.split("|")[0])
        relevant = []
        seen = {url for url, _, _ in c.sources}
        for position, hit in enumerate(response.hits, 1):
            candidate = self._record_candidate(c, hit, position)
            if not candidate:
                continue
            link, score = candidate
            hit.url = link.canonical_url
            if (
                c.accepted_site
                and normalize_domain(hit.url) == c.accepted_site
                and hit.url not in c.links
                and re.search(r"contact|اتصل|تواصل", hit.url + " " + hit.title, re.I)
            ):
                c.links.append(hit.url)
            if link.registered_domain == "facebook.com" and not SKIP_FB_PATHS.search(
                hit.url
            ):
                title = hit.title.split("|")[0].strip()
                c.facebook[hit.url] = SocialCandidate(
                    hit.url, title, hit.snippet, score_name_similarity(name, title)
                )
            if not is_hit_relevant(name, hit.title, hit.snippet):
                text = f"{hit.title} {hit.snippet}"
                if not (
                    known_phone
                    and c.job.city
                    and mentions_city(c.job.city, text)
                    and known_phone in phone_candidates(text, c.job.country)
                ):
                    continue
            relevant.append(f"{hit.title} {hit.snippet}")
            new_listing_match = (
                hit.url not in c.listing_matches
                and known_phone
                and c.job.city
                and listing_name
                and re.search(
                    rf"(?<!\w){re.escape(listing_name)}(?!\w)",
                    clean_company_name(hit.title),
                )
                and mentions_city(c.job.city, f"{hit.title} {hit.snippet}")
                and known_phone in phone_candidates(hit.snippet, c.job.country)
            )
            if new_listing_match:
                c.listing_matches.add(hit.url)
            if (hit.url not in seen or new_listing_match) and hit.snippet:
                c.observe(
                    hit.url,
                    hit.snippet,
                    "search_snippets",
                    allow_text=score["allow_snippet_text"],
                    title=hit.title,
                    scope=listing_scope(c.job, hit.url, hit.title, hit.snippet),
                )
                seen.add(hit.url)
        if not c.alias:
            c.alias = extract_bilingual_alias(name, relevant)

    def _handle_failure(self, c, page, url, verify_for):
        reason = page.failure_reason
        host = normalize_domain(page.final_url or url)
        if reason == "robots_disallowed":
            return "respect_robots"
        if reason == "connect_timeout" and verify_for is None and not c.retry_used:
            if c.can_visit(url, self.max_page_attempts, retry=True):
                c.retry_url = url
                return "retry_once"
        if (
            reason
            in {
                "dns_resolution_failure",
                "ssl_error",
                "restricted_destination",
                "http_429",
                "connect_timeout",
                "http_403",
                "http_401",
            }
            or page.failure_stage == "robots"
        ):
            c.skipped_hosts.update(filter(None, (host, normalize_domain(url))))
            return "defer_host" if reason == "http_429" else "skip_host"
        if reason in {
            "http_404",
            "http_410",
            "read_timeout",
            "empty_response",
            "javascript_required",
        }:
            if host and host == normalize_domain(url) and c.ownership_hint(url):
                c.recovery_host = host
                return "find_alternate_page"
        return "skip_url"

    def _visit(
        self,
        c: CompanyContext,
        url: str,
        subpage: bool,
        *,
        verify_for: str | None = None,
    ):
        host = normalize_domain(url)
        if self.dns_preflight and host not in c.dns_checks:
            state = preflight(url)
            c.dns_checks[host] = state
            c.urls.append(dict(canonical_url=url, dns=state))
            if state != "resolved":
                c.skipped_hosts.add(host)
                c.notes.append("dns_" + state)
                return
        c.record_visit(url)
        if not subpage and verify_for is None:
            c.site_attempts += 1
        page = self.fetcher.fetch(url, country=c.job.country)
        c.last_timings.update(page.timings)
        info = resolve(page.final_url)
        if page.redirect_chain:
            info.redirect_chain = page.redirect_chain
            info.raw_url = url
        info.canonical_url = page.meta.get("canonical") or info.canonical_url
        c.urls.append(asdict(info))
        event = dict(
            url=url,
            final_url=page.final_url,
            stage=page.failure_stage,
            http_status=page.status or None,
            error_type=page.failure_reason,
            retry_after_seconds=page.retry_after_seconds,
            browser_outcome=page.browser_outcome,
        )
        c.fetch_events.append(event)
        if page.browser_outcome:
            c.notes.append(f"website_browser:{page.browser_outcome}")
        if page.failure_reason:
            event["recovery"] = self._handle_failure(c, page, url, verify_for)
            c.notes.append(f"{page.failure_reason}: {url}")
            return
        final = page.final_url
        domain = normalize_domain(final)
        if c.v2:
            event.update(
                page_kind=page_kind(url),
                links=page.contact_links,
                detected=extract_contacts_from_text(page.text, country=c.job.country),
                structured=page.structured,
                phones=list(phone_candidates(page.text, c.job.country)),
            )
        if site_country_conflict(page.structured.get("phone"), c.job.country):
            c.notes.append("phone_country_review")
        if (
            not info.resolved_url
            or not is_official_candidate(final)
            or (c.v2 and channel(final) != "website")
            or (verify_for is not None and domain != normalize_domain(verify_for))
            or site_country_conflict(page.structured.get("phone"), c.job.country)
        ):
            event["policy_rejection"] = (
                "branch"
                if site_country_conflict(page.structured.get("phone"), c.job.country)
                else "source"
            )
            c.notes.append(f"site_rejected: {final}")
            return
        branch = page.structured.get("city")
        branch_mismatch = bool(
            branch and c.job.city and not mentions_city(c.job.city, branch)
        )
        if subpage:
            if domain != c.accepted_site or final in c.pages:
                return
        else:
            # A candidate phone can corroborate a name, never replace the name.
            # Never reuse observations from the candidate as independent identity inputs.
            hints = dict(c.original)
            if not c.original.get("phone"):
                hints.pop("phone", None)
                if any(
                    e.value == c.hint("phone")
                    and source_group(e.source_url) != source_group(final)
                    for e in c.observations.get("phone", [])
                ):
                    hints["phone"] = c.hint("phone")
            verify_start = time.monotonic()
            accepted, confidence, signals = verify_identity(
                hints, final, page.text, page.structured
            )
            named = any(
                s.startswith(("structured name", "company name")) for s in signals
            )
            trusted = (
                any(s.startswith("domain matches") for s in signals)
                and len(signals) >= 2
            )
            blob = " ".join(
                str(page.structured.get(k, "")) for k in ("company_name", "description")
            )
            ownership = c.ownership_hint(final)
            corporate_name = page.structured.get("company_name", "")
            wrong_name = bool(
                corporate_name
                and score_name_similarity(c.job.company_name, corporate_name) < 35
                and not is_hit_relevant(c.job.company_name, corporate_name)
            )
            parked = bool(
                re.search(
                    r"domain (?:is )?for sale|buy this domain|domain parking|parked domain",
                    page.text[:1500],
                    re.I,
                )
            )
            mismatch = branch_mismatch and not mentions_city(c.job.city, page.text)
            legal_name = (
                head_office_legal_name(page.text)
                if verify_for and ownership == "email domain"
                else None
            )
            legal_score = (
                score_name_similarity(c.job.company_name, legal_name)
                if legal_name
                else 0
            )
            company_site_match = legal_score >= 90
            if company_site_match:
                accepted = named = True
                confidence = max(confidence, 0.82)
                signals = [
                    f"head office legal name matches ({legal_score:.0f}%)",
                    "independently observed email domain matches",
                ]
            relation = relationship(
                c.job, final, page.text, named=named, conflict=mismatch
            )
            if c.v2:
                mismatch = mismatch or relation in {
                    "REGIONAL_BRANCH",
                    "DIFFERENT_BRANCH",
                    "PARENT_COMPANY",
                    "SUBSIDIARY",
                    "FRANCHISE",
                }
                local = bool(c.job.city and mentions_city(c.job.city, page.text))
                brand = (domain or "").split(".")[0].replace("-", "")
                independent = any(
                    s["scope"] == "SAME_ENTITY"
                    and source_group(s["url"]) != source_group(final)
                    and hints.get("phone") in phone_candidates(s["text"], c.job.country)
                    for s in c.source_records
                )
                if (
                    not ownership
                    and named
                    and corporate_name
                    and local
                    and independent
                    and hints.get("phone") in phone_candidates(page.text, c.job.country)
                    and len(brand) >= 6
                    and normalize(c.job.company_name).replace(" ", "").startswith(brand)
                    and str(page.structured.get("email") or "")
                    .lower()
                    .endswith("@" + domain)
                ):
                    ownership = (
                        "brand prefix, same-domain mailbox and independent local phone"
                    )
            info_record = c.urls[-1]
            info_record["decision"] = dict(
                signals=signals,
                ownership=ownership,
                score=confidence,
                name_conflict=wrong_name,
                parked=parked,
                branch_conflict=mismatch,
                decision="rejected",
                relationship="UNRELATED" if wrong_name else relation,
                reasons=[
                    reason
                    for flag, reason in (
                        (wrong_name, "name_conflict"),
                        (parked, "parked"),
                        (mismatch, "branch"),
                        (not ownership, "ownership"),
                        (not accepted, "identity"),
                        (confidence < self.min_site_score, "confidence"),
                        (not (named or trusted), "no_name"),
                        (has_foreign_script(blob), "script"),
                    )
                    if flag
                ],
            )
            if company_site_match:
                info_record["decision"]["head_office_legal_name"] = legal_name
            # A matching listing can support its own description without proving site ownership.
            listing_signals = (c.selected_rank or {}).get("signals", {})
            if (
                c.job.tier == "silver"
                and "description" in c.wanted
                and 200 <= page.status < 300
                and c.job.city
                and {"name", "city"} <= listing_signals.keys()
                and not any(weight < 0 for weight in listing_signals.values())
                and not (
                    wrong_name or parked or branch_mismatch or mismatch or has_foreign_script(blob)
                )
                and normalize_domain(url) == domain
                and mentions_city(c.job.city, page.text)
                and is_hit_relevant(c.job.company_name, corporate_name, page.text[:1200])
                and relationship(c.job, final, page.text, named=True) == "SAME_BRAND"
            ):
                description_text = page.text[:30000] + "\n" + str(page.structured.get("description") or "")
                c.description_pages[resolve(final).canonical_url] = squash_for_match(description_text)
            c.last_timings["identity_ms"] = round(
                (time.monotonic() - verify_start) * 1000, 3
            )
            if (
                verify_for is None
                and ownership == "email domain"
                and not named
                and not (wrong_name or parked or mismatch or has_foreign_script(blob))
            ):
                candidates = list(page.contact_links)
                candidates.extend(
                    link
                    for record in c.urls
                    if (link := record.get("canonical_url"))
                    and re.search(
                        r"/(?:about|contact)(?:[-_/]|$)", urlsplit(link).path, re.I
                    )
                )
                for link in dict.fromkeys(candidates):
                    if normalize_domain(link) != domain or not c.can_visit(
                        link, self.max_page_attempts
                    ):
                        continue
                    self._visit(c, link, False, verify_for=final)
                    if c.accepted_site == domain:
                        info_record["decision"]["decision"] = "verified_by_subpage"
                        return
            if (
                wrong_name
                or parked
                or (mismatch and (c.v2 or not company_site_match))
                or confidence < self.min_site_score
                or not ownership
                or not accepted
                or not (named or trusted)
                or has_foreign_script(blob)
            ):
                if verify_for is not None:
                    return
                c.rejected.add(source_group(final))
                for flag, code in (
                    (wrong_name, "name_conflict"),
                    (parked, "parked"),
                    (mismatch, "branch_review"),
                ):
                    if flag:
                        c.notes.append(code)
                c.notes.append(f"identity_rejected: {final}")
                return
            info_record["decision"]["decision"] = (
                "verified_company_site" if company_site_match else "verified"
            )
            c.accepted_site = domain
            c.signals.append(ownership)
            c.signals.extend(signals)
            c.confidence = confidence
            c.links = [
                u
                for u in page.contact_links
                if normalize_domain(u) == domain and u != final
            ]
            if c.v2:
                for link in c.links:
                    label = page.meta.get("link:" + link)
                    if label:
                        c.candidates.setdefault(link, []).append((label, ""))
            c.accept(
                {
                    k: FieldEvidence(
                        value=v,
                        source_url=final,
                        method="search",
                        confidence=confidence,
                    )
                    for k, v in (
                        ("domain", domain),
                        ("website", normalize_website(verify_for or final)),
                    )
                    if v
                }
            )
        c.pages.append(final)
        if branch_mismatch:
            c.notes.append(f"branch_details_skipped: {final}")
            return
        c.observe(final, page.text, "structured", page.structured, scope="SAME_ENTITY")

    def _social(self, c: CompanyContext):
        c.social_done = True
        hints = c.facts()
        for k in ("phone", "email"):
            if c.hint(k):
                hints[k] = c.hint(k)
        if c.accepted_site:
            hints["domain"] = c.accepted_site
        elif c.site_attempts:
            hints.pop("website", None)
            hints.pop("domain", None)
        search_hits = []
        result, queries = self.social_tool.lookup(
            c.job.company_name,
            country=c.job.country,
            city=c.hint("city"),
            known=hints,
            extra_candidates=list(c.facebook.values()),
            max_queries=0
            if c.v2 or c.search_down
            else min(2, self.max_queries_per_lead - len(c.queries)),
            search_hits=search_hits,
        )
        c.queries.extend(queries)
        seen = {url for url, _, _ in c.sources}
        for hit in search_hits:
            candidate = self._record_candidate(c, hit)
            if not candidate:
                continue
            link, score = candidate
            hit.url = link.canonical_url
            if (
                hit.snippet
                and hit.url not in seen
                and "facebook.com/" not in hit.url.lower()
                and is_hit_relevant(c.job.company_name, hit.title, hit.snippet)
            ):
                c.observe(
                    hit.url,
                    hit.snippet,
                    "search_snippets",
                    allow_text=score["allow_snippet_text"],
                    title=hit.title,
                    scope=listing_scope(c.job, hit.url, hit.title, hit.snippet),
                )
                seen.add(hit.url)
        if result.skipped_reason or not result.url or not result.text:
            c.notes.append(f"social_skipped: {result.skipped_reason}")
            return
        phone = extract_contacts_from_text(result.text, country=c.job.country).get(
            "phone"
        )
        if phone_contradicts_country(phone, c.job.country):
            c.notes.append("social_skipped: country_mismatch")
            return
        if not resolve(result.url).canonical_url:
            c.notes.append("invalid_social_url")
            return
        c.strong_social = result.match_confidence == "high" and is_hit_relevant(
            c.job.company_name, result.text[:200]
        )
        c.pages.append(result.url)
        c.observe(
            result.url,
            result.text,
            "social",
            scope=relationship(
                c.job, result.url, result.text, named=True, verified=c.strong_social
            ),
        )

    def enrich(self, job: EnrichmentJob, *, resume=False) -> EnrichmentResult:
        start = time.monotonic()
        usage = self.extractor.session.usage
        usage.clear()
        c = CompanyContext(
            job,
            v2=self.v2,
            max_domains=self.max_domains,
            exploratory_limit=self.exploratory_limit,
            max_unique_domains=self.max_unique_domains,
            max_pages_per_site=self.max_pages_per_site,
        )
        if resume:
            c = self.deferred.load(job)
        session = self.extractor.session
        session.calls.clear()
        if isinstance(self.fetcher, PoliteFetcher):
            self.fetcher.start_job()
        stale = 0
        stop_reason = None
        while True:
            if resume:
                action = Action("extract", "", "resume checkpoint")
            else:
                action = next_action(
                    c,
                    self.max_queries_per_lead,
                    self.max_page_attempts,
                    self.extractor.available,
                )
            if action is None:
                break
            if time.monotonic() - start >= self.max_seconds or (
                stale >= self.max_stale and action.kind not in ("visit", "contact_page")
            ):
                stop_reason = (
                    "timeout"
                    if time.monotonic() - start >= self.max_seconds
                    else "stalled"
                )
                c.notes.append(stop_reason)
                if (
                    c.v2
                    and c.sources
                    and not c.extraction_count
                    and self.extractor.available
                    and set(c.remaining())
                    & {"industry", "description", "address", "city"}
                    and stop_reason == "stalled"
                ):
                    action = Action("extract", "", "extract before stop")
                else:
                    break
            before = set(c.filled)
            t = time.monotonic()
            claims, notes, queries = len(c.claims), len(c.notes), len(c.queries)
            source_count = len(c.sources)
            site_count = len(c.sites)
            calls = len(session.calls)
            c.cache_hit = False
            c.last_timings = {}
            previous_attempts = c.page_attempts
            c.fetch_events = []
            if action.reason == "retry connect timeout":
                c.retry_used = True
                c.retry_url = None
            if action.reason == "find alternate page":
                c.recovery_host = None
            if action.reason == "generated domain":
                c.generated += 1
            if action.reason == "exploratory candidate":
                c.exploratory_attempts += 1
            if action.kind == "search":
                group = {
                    "map listing": "map",
                    "social links": "social",
                    "social contacts": "social",
                    "listing contacts": "directory",
                    "public registry": "registry",
                }.get(action.reason, "website")
                c.channel_queries[group] = c.channel_queries.get(group, 0) + 1
                self._search(c, action.target)
            elif action.kind in ("visit", "contact_page"):
                self._visit(c, action.target, action.kind == "contact_page")
            elif action.kind == "social":
                self._social(c)
            elif action.kind == "extract":
                allowed = (
                    ("description", "industry")
                    if c.extraction_count
                    else ("city", "address", "description", "industry")
                )
                fields = [k for k in c.remaining() if k in allowed]
                sources = follow_up_sources(c) if c.extraction_count else c.sources
                if self.deferred and c.v2:
                    self.deferred.save(c)
                c.extraction_count += 1
                c.extracted_through = len(c.sources)
                c.accept(
                    self.extractor.extract(
                        job.company_name, job.country, fields, sources
                    )
                )
                if (
                    self.deferred
                    and c.v2
                    and (
                        (len(session.calls) > calls and not session.calls[-1]["error"])
                        or usage["extract_cache_hits"]
                    )
                ):
                    self.deferred.complete(job)
            else:
                raise ValueError(action.kind)
            new_ids = [x["id"] for x in c.claims[claims:]]
            added = sorted(set(c.filled) - before)
            stale = (
                0
                if added
                or new_ids
                or len(c.sources) > source_count
                or len(c.sites) > site_count
                else stale + 1
            )
            events = session.calls[calls:]
            failures = [e["error"] for e in events if e["error"]]
            changes = c.notes[notes:]
            fetch_errors = [e["error_type"] for e in c.fetch_events if e["error_type"]]
            if action.kind == "social" and len(c.queries) == queries and not new_ids:
                stale = max(0, stale - 1)
            c.trace.append(
                dict(
                    action=action.kind,
                    candidate_ranking=c.selected_rank,
                    expected_benefit={
                        "search": "independent company evidence",
                        "visit": "verify ownership",
                        "contact_page": "same-site contacts",
                        "social": "public business identifiers",
                        "extract": "supported missing attributes",
                    }[action.kind],
                    cost={
                        "model_calls": len(events),
                        "page_attempts": c.page_attempts - previous_attempts,
                        "search_requests": len(c.queries) - queries,
                        "currency": None,
                    },
                    reason=action.reason,
                    target=action.target,
                    added=added,
                    new_fields=added,
                    new_evidence_ids=new_ids,
                    triggers=[
                        x["id"]
                        for x in c.claims[:claims]
                        if x["field"] in ("phone", "email", "address")
                    ],
                    source_ids=[
                        i for i in range(source_count) if c.sources[i][2] == "social"
                    ],
                    duration_ms=round((time.monotonic() - t) * 1000, 3),
                    timings=c.last_timings,
                    status="error"
                    if failures or c.search_down or fetch_errors
                    else "partial"
                    if changes
                    else "useful"
                    if not stale
                    else "no_gain",
                    rejected_candidates=[n for n in changes if "rejected" in n],
                    fetch_events=c.fetch_events,
                    error_type=(
                        fetch_errors
                        + failures
                        + [n for n in changes if not n.startswith("website_browser:")]
                        or [None]
                    )[0],
                    cache_hit=c.cache_hit,
                    queries=len(c.queries) - queries,
                    tokens_used=sum(x["tokens"] for x in events)
                    if all(x["tokens"] is not None for x in events)
                    else None,
                    visited_domains=len(c.attempts_by_domain),
                    domain_budget_exhausted=len(c.attempts_by_domain)
                    >= c.max_unique_domains,
                    remaining_budget=dict(
                        queries=self.max_queries_per_lead - len(c.queries),
                        unique_domains=c.max_unique_domains - len(c.attempts_by_domain),
                        generated_domains=c.max_domains - c.generated,
                        exploratory_visits=c.exploratory_limit - c.exploratory_attempts,
                        page_attempts=self.max_page_attempts - c.page_attempts,
                        pages_by_domain={
                            host: c.max_pages_per_site - count
                            for host, count in c.attempts_by_domain.items()
                        },
                        seconds=max(
                            0, round(self.max_seconds - (time.monotonic() - start), 2)
                        ),
                    ),
                )
            )
            if (c.v2 or resume) and action.kind == "extract":
                break
        if not stop_reason:
            if not c.remaining():
                stop_reason = "complete"
            elif c.search_down:
                stop_reason = "search_unavailable"
            elif c.page_attempts >= self.max_page_attempts:
                stop_reason = "page_budget"
            elif len(c.queries) >= self.max_queries_per_lead:
                stop_reason = "query_budget"
            else:
                stop_reason = "discovery_exhausted"
        if c.trace:
            c.trace[-1].update(stop_reason=stop_reason, unresolved_fields=c.remaining())
        if usage["rate_limits"] or usage["quota_skips"]:
            c.notes.append("llm_rate_limited")
        if usage["budget_skips"]:
            c.notes.append("model_budget")
        if usage["errors"]:
            c.notes.append("llm_error")
        status = (
            "enriched" if not c.remaining() else "partial" if c.filled else "not_found"
        )
        policy = decide(c, self.min_site_score)
        failed = bool(
            usage["errors"]
            or usage["quota_skips"]
            or usage["rate_limits"]
            or c.search_down
        )
        execution = (
            "timeout"
            if "timeout" in c.notes
            else "degraded"
            if failed and c.filled
            else "provider_error"
            if failed
            else "identity_rejected"
            if c.rejected and not c.filled and not c.v2
            else status
        )
        result = EnrichmentResult(
            verification=policy,
            qualification=c.qualification,
            source_records=c.source_records,
            domain_lifecycle=lifecycle(c.urls, c.trace, c.claims) if c.v2 else [],
            industry_prediction=industry_result(
                c.facts().get("industry"),
                [
                    e["id"]
                    for e in c.claims
                    if e["field"] == "industry"
                    and e["normalized_value"] == c.facts().get("industry")
                ],
            ),
            description_claims=[
                part
                for e in c.claims
                if e["field"] == "description"
                and e["normalized_value"] == c.facts().get("description")
                for part in e.get("claims", [])
            ],
            outcome=(
                "COMPLETE"
                if not c.remaining()
                else "RATE_LIMITED"
                if usage["rate_limits"]
                else "PROVIDER_UNAVAILABLE"
                if failed
                else "PARTIAL_SUCCESS"
                if c.filled
                else "EXTRACTION_FAILED"
                if c.sources
                else "NO_EVIDENCE_FOUND"
            ),
            stop_detail=dict(
                reason=stop_reason,
                missing=c.remaining(),
                channel_queries=c.channel_queries,
                stale_steps=stale,
                no_useful_action=stop_reason == "discovery_exhausted",
                budget_exhausted=stop_reason
                in ("page_budget", "query_budget", "timeout"),
                model_available=self.extractor.available,
                suppressed=sorted(c.suppressed_queries),
                provider_failed=failed,
                gold_eligible=not policy["blocking_reasons"],
                complete=not c.remaining(),
                dns=c.dns_checks,
            ),
            evidence_store=c.claims,
            url_records=c.urls,
            execution_status=execution,
            stop_reason=stop_reason,
            provider_calls=session.calls.copy(),
            company_id=job.company_id,
            company_key=job.company_key,
            status=status,
            identity_confidence=max(c.confidence, policy["listing_confidence"]),
            identity_evidence=[*c.signals, *policy["listing_evidence"]],
            filled=c.filled,
            conflicts=c.conflicts,
            still_missing=c.remaining(),
            pages_read=c.pages,
            queries_used=c.queries,
            notes=c.notes,
            action_trace=c.trace,
            seconds=round(time.monotonic() - start, 3),
            previous_level=compute_data_level(c.original),
            new_level=compute_data_level(c.facts()),
            llm_usage=dict(usage),
        )
        if not job.dry_run:
            self.writer.write(job, result)
        return result
