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
from agents.enricher.rules.identity import (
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
    normalize_website,
)
from agents.enricher.rules.sources import (
    extract_bilingual_alias,
    has_foreign_script,
    is_official_candidate,
    phone_contradicts_country,
    site_country_conflict,
    source_group,
)
from agents.enricher.rules.urls import resolve
from agents.enricher.rules.verification import decide
from agents.enricher.runtime.writer import DryRunWriter, ResultWriter
from agents.enricher.workflow.context import CompanyContext
from agents.enricher.workflow.extractor import LLMFieldExtractor
from agents.enricher.workflow.planner import follow_up_sources, next_action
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
        max_queries_per_lead: int = 12,
        max_domains: int = 0,
        max_seconds: float = 150,
        max_stale: int = 6,
        min_site_score: float = 0.82,
        exploratory_limit: int = 0,
    ):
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
        self.max_pages_per_site = max_pages_per_site
        self.max_queries_per_lead = max(0, max_queries_per_lead)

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
        relevant = []
        seen = {url for url, _, _ in c.sources}
        for rank, hit in enumerate(response.hits, 1):
            link = resolve(hit.url, provider=hit.engine)
            c.urls.append(hit.provenance or asdict(link))
            if not link.canonical_url:
                continue
            hit.url = link.canonical_url
            if link.registered_domain == "facebook.com" and not SKIP_FB_PATHS.search(hit.url):
                title = hit.title.split("|")[0].strip()
                c.facebook[hit.url] = SocialCandidate(
                    hit.url, title, hit.snippet, score_name_similarity(name, title)
                )
            if not is_hit_relevant(name, hit.title, hit.snippet):
                continue
            relevant.append(f"{hit.title} {hit.snippet}")
            if hit.url not in seen and hit.snippet:
                c.observe(hit.url, hit.snippet, "search_snippets")
                seen.add(hit.url)
            c.offer_site(hit.url)
            if c.exploratory_limit and hit.url in c.sites:
                # Relevance was checked above. Rank by the stronger of title and
                # domain-label similarity, using provider order to break ties.
                label = link.registered_domain.split(".")[0].replace("-", " ")
                title = hit.title.split("|")[0]
                score = max(score_name_similarity(name, title), score_name_similarity(name, label))
                c.exploratory_scores.setdefault(hit.url, (score, rank))
        if not c.alias:
            c.alias = extract_bilingual_alias(name, relevant)

    def _visit(
        self, c: CompanyContext, url: str, subpage: bool, *, verify_for: str | None = None
    ):
        c.visited.add(url)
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
        if page.browser_outcome:
            c.notes.append(f"website_browser:{page.browser_outcome}")
        if page.blocked or page.error or not page.text:
            c.notes.append(f"site_unavailable: {url}")
            return
        final = page.final_url
        domain = normalize_domain(final)
        if site_country_conflict(page.structured.get("phone"), c.job.country):
            c.notes.append("phone_country_review")
        if (
            not info.resolved_url
            or not is_official_candidate(final)
            or (verify_for is not None and domain != normalize_domain(verify_for))
            or site_country_conflict(page.structured.get("phone"), c.job.country)
        ):
            c.notes.append(f"site_rejected: {final}")
            return
        branch = page.structured.get("city")
        branch_mismatch = bool(branch and c.job.city and not mentions_city(c.job.city, branch))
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
                    e.value == c.hint("phone") and source_group(e.source_url) != source_group(final)
                    for e in c.observations.get("phone", [])
                ):
                    hints["phone"] = c.hint("phone")
            verify_start = time.monotonic()
            accepted, confidence, signals = verify_identity(hints, final, page.text, page.structured)
            named = any(s.startswith(("structured name", "company name")) for s in signals)
            trusted = any(s.startswith("domain matches") for s in signals) and len(signals) >= 2
            blob = " ".join(str(page.structured.get(k, "")) for k in ("company_name", "description"))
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
            legal_name = head_office_legal_name(page.text) if verify_for and ownership == "email domain" else None
            legal_score = score_name_similarity(c.job.company_name, legal_name) if legal_name else 0
            company_site_match = legal_score >= 90
            if company_site_match:
                accepted = named = True
                confidence = max(confidence, 0.82)
                signals = [
                    f"head office legal name matches ({legal_score:.0f}%)",
                    "independently observed email domain matches",
                ]
            info_record = c.urls[-1]
            info_record["decision"] = dict(
                signals=signals, ownership=ownership, score=confidence, name_conflict=wrong_name,
                parked=parked, branch_conflict=mismatch, decision="rejected",
            )
            if company_site_match:
                info_record["decision"]["head_office_legal_name"] = legal_name
            c.last_timings["identity_ms"] = round((time.monotonic() - verify_start) * 1000, 3)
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
                    and re.search(r"/(?:about|contact)(?:[-_/]|$)", urlsplit(link).path, re.I)
                )
                for link in dict.fromkeys(candidates):
                    if len(c.visited) >= self.max_pages_per_site:
                        break
                    if link in c.visited or normalize_domain(link) != domain:
                        continue
                    self._visit(c, link, False, verify_for=final)
                    if c.accepted_site == domain:
                        info_record["decision"]["decision"] = "verified_by_subpage"
                        return
            if (
                wrong_name
                or parked
                or (mismatch and not company_site_match)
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
            info_record["decision"]["decision"] = "verified_company_site" if company_site_match else "verified"
            c.accepted_site = domain
            c.signals.append(ownership)
            c.signals.extend(signals)
            c.confidence = confidence
            c.links = [u for u in page.contact_links if normalize_domain(u) == domain and u != final]
            c.accept(
                {
                    k: FieldEvidence(value=v, source_url=final, method="search", confidence=confidence)
                    for k, v in (("domain", domain), ("website", normalize_website(verify_for or final)))
                    if v
                }
            )
        c.pages.append(final)
        if branch_mismatch:
            c.notes.append(f"branch_details_skipped: {final}")
            return
        c.observe(final, page.text, "structured", page.structured)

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
            max_queries=0 if c.search_down else min(2, self.max_queries_per_lead - len(c.queries)),
            search_hits=search_hits,
        )
        c.queries.extend(queries)
        seen = {url for url, _, _ in c.sources}
        for hit in search_hits:
            if not resolve(hit.url).canonical_url:
                continue
            if (
                hit.snippet
                and hit.url not in seen
                and "facebook.com/" not in hit.url.lower()
                and is_hit_relevant(c.job.company_name, hit.title, hit.snippet)
            ):
                c.observe(hit.url, hit.snippet, "search_snippets")
                c.offer_site(hit.url)
                seen.add(hit.url)
        if result.skipped_reason or not result.url or not result.text:
            c.notes.append(f"social_skipped: {result.skipped_reason}")
            return
        phone = extract_contacts_from_text(result.text, country=c.job.country).get("phone")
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
        c.observe(result.url, result.text, "social")

    def enrich(self, job: EnrichmentJob) -> EnrichmentResult:
        start = time.monotonic()
        usage = self.extractor.session.usage
        usage.clear()
        c = CompanyContext(job, max_domains=self.max_domains, exploratory_limit=self.exploratory_limit)
        session = self.extractor.session
        session.calls.clear()
        if isinstance(self.fetcher, PoliteFetcher):
            self.fetcher.start_job()
        stale = 0
        while action := next_action(
            c, self.max_queries_per_lead, self.max_pages_per_site, self.extractor.available
        ):
            if time.monotonic() - start >= self.max_seconds or (
                stale >= self.max_stale and action.kind not in ("visit", "contact_page")
            ):
                c.notes.append("timeout" if stale < self.max_stale else "stalled")
                break
            before = set(c.filled)
            t = time.monotonic()
            claims, notes, queries = len(c.claims), len(c.notes), len(c.queries)
            source_count = len(c.sources)
            site_count = len(c.sites)
            calls = len(session.calls)
            c.cache_hit = False
            c.last_timings = {}
            if action.kind in ("visit", "contact_page") and len(c.visited) >= self.max_pages_per_site:
                c.notes.append("page_budget")
                break
            if action.reason == "generated domain":
                c.generated += 1
            if action.reason == "exploratory candidate":
                c.exploratory_attempts += 1
            if action.kind == "search":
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
                c.extraction_count += 1
                c.extracted_through = len(c.sources)
                c.accept(self.extractor.extract(job.company_name, job.country, fields, sources))
            else:
                raise ValueError(action.kind)
            new_ids = [x["id"] for x in c.claims[claims:]]
            added = sorted(set(c.filled) - before)
            stale = (
                0
                if added or new_ids or len(c.sources) > source_count or len(c.sites) > site_count
                else stale + 1
            )
            events = session.calls[calls:]
            failures = [e["error"] for e in events if e["error"]]
            changes = c.notes[notes:]
            if action.kind == "social" and len(c.queries) == queries and not new_ids:
                stale = max(0, stale - 1)
            c.trace.append(
                dict(
                    action=action.kind,
                    expected_benefit={
                        "search": "independent company evidence",
                        "visit": "verify ownership",
                        "contact_page": "same-site contacts",
                        "social": "public business identifiers",
                        "extract": "supported missing attributes",
                    }[action.kind],
                    cost={
                        "model_calls": len(events),
                        "page_attempts": int(action.kind in ("visit", "contact_page")),
                        "search_requests": len(c.queries) - queries,
                        "currency": None,
                    },
                    reason=action.reason,
                    target=action.target,
                    added=added,
                    new_fields=added,
                    new_evidence_ids=new_ids,
                    triggers=[
                        x["id"] for x in c.claims[:claims] if x["field"] in ("phone", "email", "address")
                    ],
                    source_ids=[i for i in range(source_count) if c.sources[i][2] == "social"],
                    duration_ms=round((time.monotonic() - t) * 1000, 3),
                    timings=c.last_timings,
                    status="error"
                    if failures or c.search_down
                    else "partial"
                    if changes
                    else "useful"
                    if not stale
                    else "no_gain",
                    rejected_candidates=[n for n in changes if "rejected" in n],
                    error_type=(failures + changes or [None])[0],
                    cache_hit=c.cache_hit,
                    queries=len(c.queries) - queries,
                    tokens_used=sum(x["tokens"] for x in events)
                    if all(x["tokens"] is not None for x in events)
                    else None,
                    remaining_budget=dict(
                        queries=self.max_queries_per_lead - len(c.queries),
                        domains=c.max_domains - c.generated,
                        seconds=round(self.max_seconds - (time.monotonic() - start), 2),
                    ),
                )
            )
        if usage["rate_limits"] or usage["quota_skips"]:
            c.notes.append("llm_rate_limited")
        if usage["budget_skips"]:
            c.notes.append("model_budget")
        if usage["errors"]:
            c.notes.append("llm_error")
        status = "enriched" if not c.remaining() else "partial" if c.filled else "not_found"
        policy = decide(c, self.min_site_score)
        failed = bool(usage["errors"] or usage["quota_skips"] or usage["rate_limits"] or c.search_down)
        execution = (
            "timeout"
            if "timeout" in c.notes
            else "degraded"
            if failed and c.filled
            else "provider_error"
            if failed
            else "identity_rejected"
            if c.rejected and not c.filled
            else status
        )
        result = EnrichmentResult(
            verification=policy,
            evidence_store=c.claims,
            url_records=c.urls,
            execution_status=execution,
            provider_calls=session.calls.copy(),
            company_id=job.company_id,
            company_key=job.company_key,
            status=status,
            identity_confidence=c.confidence,
            identity_evidence=c.signals,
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
