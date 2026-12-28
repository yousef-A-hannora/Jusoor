"""Progressive enrichment with shared search, extraction and writing tools."""
import time

from agents.enricher.integrations.fetcher import PoliteFetcher
from agents.enricher.integrations.search import SearxngSearchTool
from agents.enricher.integrations.social import FacebookLookupTool, SKIP_FB_PATHS, SocialCandidate
from agents.enricher.rules.identity import is_hit_relevant, score_name_similarity, verify_identity
from agents.enricher.rules.normalize import (
    compute_data_level, extract_contacts_from_text, normalize_domain, normalize_website,
)
from agents.enricher.rules.sources import (
    extract_bilingual_alias, has_foreign_script, is_official_candidate,
    phone_contradicts_country, site_country_conflict, source_group,
)
from agents.enricher.runtime.writer import DryRunWriter, ResultWriter
from agents.enricher.workflow.context import CompanyContext
from agents.enricher.workflow.extractor import LLMFieldExtractor
from agents.enricher.workflow.planner import follow_up_sources, next_action
from shared.schemas.enrichment_schemas import EnrichmentJob, EnrichmentResult, FieldEvidence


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
    ):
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
        if response.unavailable:
            c.search_down = True
            c.notes.append("search_unavailable")
            return
        name = c.job.company_name
        relevant = []
        seen = {url for url, _, _ in c.sources}
        for hit in response.hits:
            if "facebook.com/" in hit.url.lower() and not SKIP_FB_PATHS.search(hit.url):
                title = hit.title.split("|")[0].strip()
                c.facebook[hit.url] = SocialCandidate(hit.url, title, hit.snippet, score_name_similarity(name, title))
            if not is_hit_relevant(name, hit.title, hit.snippet):
                continue
            relevant.append(f"{hit.title} {hit.snippet}")
            if hit.url not in seen and hit.snippet:
                c.observe(hit.url, hit.snippet, "search_snippets")
                seen.add(hit.url)
            c.offer_site(hit.url)
        if not c.alias:
            c.alias = extract_bilingual_alias(name, relevant)

    def _visit(self, c: CompanyContext, url: str, subpage: bool):
        c.visited.add(url)
        if not subpage:
            c.site_attempts += 1
        page = self.fetcher.fetch(url, country=c.job.country)
        if page.browser_outcome:
            c.notes.append(f"website_browser:{page.browser_outcome}")
        if page.blocked or page.error or not page.text:
            c.notes.append(f"site_unavailable: {url}")
            return
        final = page.final_url
        domain = normalize_domain(final)
        if not is_official_candidate(final) or site_country_conflict(page.structured.get("phone"), c.job.country):
            c.notes.append(f"site_rejected: {final}")
            return
        if subpage:
            if domain != c.accepted_site or final in c.pages:
                return
        else:
            # A candidate phone can corroborate a name, never replace the name.
            hints = c.facts()
            if not c.original.get("phone"):
                hints.pop("phone", None)
                if any(e.value == c.hint("phone") and source_group(e.source_url) != source_group(final)
                       for e in c.observations.get("phone", [])):
                    hints["phone"] = c.hint("phone")
            accepted, confidence, signals = verify_identity(hints, final, page.text, page.structured)
            named = any(s.startswith(("structured name", "company name")) for s in signals)
            trusted = any(s.startswith("domain matches") for s in signals) and len(signals) >= 2
            blob = " ".join(str(page.structured.get(k, "")) for k in ("company_name", "description"))
            ownership = c.ownership_hint(final)
            if not ownership or not accepted or not (named or trusted) or has_foreign_script(blob):
                c.notes.append(f"identity_rejected: {final}")
                return
            c.accepted_site = domain
            c.signals.append(ownership)
            c.signals.extend(signals)
            c.confidence = confidence
            c.links = [u for u in page.contact_links if normalize_domain(u) == domain and u != final]
            c.accept({k: FieldEvidence(value=v, source_url=final, method="search", confidence=confidence)
                      for k, v in (("domain", domain), ("website", normalize_website(final))) if v})
        c.pages.append(final)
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
            c.job.company_name, country=c.job.country, city=c.hint("city"), known=hints,
            extra_candidates=list(c.facebook.values()),
            max_queries=0 if c.search_down else min(2, self.max_queries_per_lead - len(c.queries)),
            search_hits=search_hits,
        )
        c.queries.extend(queries)
        seen = {url for url, _, _ in c.sources}
        for hit in search_hits:
            if (hit.snippet and hit.url not in seen and "facebook.com/" not in hit.url.lower()
                    and is_hit_relevant(c.job.company_name, hit.title, hit.snippet)):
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
        c.pages.append(result.url)
        c.observe(result.url, result.text, "social")

    def enrich(self, job: EnrichmentJob) -> EnrichmentResult:
        start = time.monotonic()
        usage = self.extractor.session.usage
        usage.clear()
        c = CompanyContext(job)
        while action := next_action(c, self.max_queries_per_lead, self.max_pages_per_site, self.extractor.available):
            before = set(c.filled)
            if action.kind == "search":
                self._search(c, action.target)
            elif action.kind in ("visit", "contact_page"):
                self._visit(c, action.target, action.kind == "contact_page")
            elif action.kind == "social":
                self._social(c)
            elif action.kind == "extract":
                allowed = ("description", "industry") if c.extraction_count else ("city", "address", "description", "industry")
                fields = [k for k in c.remaining() if k in allowed]
                sources = follow_up_sources(c) if c.extraction_count else c.sources
                c.extraction_count += 1
                c.extracted_through = len(c.sources)
                c.accept(self.extractor.extract(job.company_name, job.country, fields, sources))
            else:
                raise ValueError(action.kind)
            c.trace.append(dict(action=action.kind, reason=action.reason, target=action.target,
                                added=sorted(set(c.filled) - before),
                                hints={k: sorted({e.source_url for e in obs}) for k, obs in c.observations.items()}))
        if usage["rate_limits"] or usage["quota_skips"]:
            c.notes.append("llm_rate_limited")
        if usage["errors"]:
            c.notes.append("llm_error")
        status = "enriched" if not c.remaining() else "partial" if c.filled else "not_found"
        result = EnrichmentResult(
            company_id=job.company_id, company_key=job.company_key, status=status,
            identity_confidence=c.confidence, identity_evidence=c.signals,
            filled=c.filled, conflicts=c.conflicts, still_missing=c.remaining(),
            pages_read=c.pages, queries_used=c.queries, notes=c.notes, action_trace=c.trace,
            seconds=round(time.monotonic() - start, 3), previous_level=compute_data_level(c.original),
            new_level=compute_data_level(c.facts()), llm_usage=dict(usage),
        )
        if not job.dry_run:
            self.writer.write(job, result)
        return result
