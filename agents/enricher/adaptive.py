"""Progressive enrichment with shared search, extraction and writing tools."""
import logging
import time

from agents.enricher.context import CompanyContext, candidate_site, source_group
from agents.enricher.identity import is_hit_relevant, score_name_similarity, verify_identity
from agents.enricher.pipeline import (
    EnrichmentPipeline, _extract_bilingual_alias, _has_foreign_script,
    _phone_contradicts_country, _site_country_conflict,
)
from agents.enricher.planner import follow_up_sources, next_action
from agents.enricher.tools.normalize import (
    compute_data_level, extract_contacts_from_text, normalize_domain, normalize_website,
)
from agents.enricher.tools.social import SKIP_FB_PATHS, SocialCandidate
from shared.config import use_collector
from shared.schemas.enrichment_schemas import EnrichmentJob, EnrichmentResult, FieldEvidence

use_collector()
from harness.collector import people, structured  # noqa: E402

logger = logging.getLogger("jusoor.enricher")


class AdaptivePipeline(EnrichmentPipeline):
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
            relevant.append(hit)
            if hit.url not in seen and hit.snippet:
                c.observe(hit.url, hit.snippet, "search_snippets")
                seen.add(hit.url)
            c.offer_site(hit.url)
        if not c.alias:
            c.alias = _extract_bilingual_alias(name, relevant)

    def _visit(self, c: CompanyContext, url: str, subpage: bool):
        c.visited.add(url)
        if not subpage:
            c.site_attempts += 1
        page = self.fetcher.fetch(url, country=c.job.country)
        if page.blocked or page.error or not page.text:
            c.notes.append(f"site_unavailable: {url}")
            return
        final = page.final_url
        domain = normalize_domain(final)
        if not candidate_site(final) or _site_country_conflict(page, c.job.country):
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
            if not ownership or not accepted or not (named or trusted) or _has_foreign_script(blob):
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
        self._people(c, page)

    def _people(self, c: CompanyContext, page):
        """The decision makers that a page of the company's own website names (RULES.md rule 1), each with that page."""
        try:
            c.people += [{**p, "source_url": page.final_url} for p in people.extract(page.html, page.final_url)]
            if not c.team_page:
                c.team_page = next(iter(structured.contact_links(page.html, page.final_url, 1, structured.TEAM_WORDS)), None)
        except Exception as error:                   # the fields of the company matter more than a page that cannot be read
            logger.warning("people on %s: %r", page.final_url, error)

    def _team(self, c: CompanyContext):
        """One more page of an accepted website: the one about its team or its management, when it links to one."""
        url = c.team_page
        if not c.accepted_site or not url or url in c.visited or url in c.pages or normalize_domain(url) != c.accepted_site:
            return
        c.visited.add(url)
        page = self.fetcher.fetch(url, country=c.job.country)
        if not page.blocked and not page.error and page.html and normalize_domain(page.final_url) == c.accepted_site:
            c.pages.append(page.final_url)
            self._people(c, page)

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
        if _phone_contradicts_country(phone, c.job.country):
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
        self._team(c)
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
            new_level=compute_data_level(c.facts()), llm_usage=dict(usage), people=c.people,
        )
        if not job.dry_run:
            self.writer.write(job, result)
        return result
