"""Deterministic per-company enrichment state machine."""

import time
from typing import Any

from agents.enricher.extractor import LLMFieldExtractor
from agents.enricher.identity import verify_identity
from agents.enricher.tools.fetcher import PoliteFetcher
from agents.enricher.tools.normalize import compute_data_level, normalize_domain, normalize_field
from agents.enricher.tools.search import SKIP_OFFICIAL_HOSTS, SearxngSearchTool
from agents.enricher.tools.social import FacebookLookupTool
from agents.enricher.tools.writer import DryRunWriter, ResultWriter
from shared.schemas.enrichment_schemas import (
    ENRICHABLE_FIELDS,
    EnrichmentJob,
    EnrichmentResult,
    FieldConflict,
    FieldEvidence,
)


def _is_official_candidate(url: str) -> bool:
    domain = normalize_domain(url)
    if not domain:
        return False
    return not any(domain == h or domain.endswith("." + h) for h in SKIP_OFFICIAL_HOSTS)


def _merge_evidence(
    target: dict[str, FieldEvidence],
    conflicts: list[FieldConflict],
    known: dict[str, Any],
    new_items: dict[str, FieldEvidence],
) -> None:
    for field, evidence in new_items.items():
        existing = known.get(field)
        if existing:
            if str(existing).strip().lower() != evidence.value.strip().lower():
                conflicts.append(
                    FieldConflict(
                        field=field,
                        existing_value=str(existing),
                        candidate_value=evidence.value,
                        source_url=evidence.source_url,
                        snippet=evidence.snippet,
                    )
                )
            continue
        if field not in target:
            target[field] = evidence


class EnrichmentPipeline:
    """Orchestrates specialized tools deterministically with bounded LLM extraction."""

    def __init__(
        self,
        *,
        search_tool: SearxngSearchTool,
        fetcher: PoliteFetcher,
        social_tool: FacebookLookupTool,
        extractor: LLMFieldExtractor,
        writer: ResultWriter | None = None,
        max_pages_per_site: int = 3,
        max_queries_per_lead: int = 4,
    ):
        self.search_tool = search_tool
        self.fetcher = fetcher
        self.social_tool = social_tool
        self.extractor = extractor
        self.writer = writer or DryRunWriter()
        self.max_pages_per_site = max_pages_per_site
        self.max_queries_per_lead = max_queries_per_lead

    def enrich(self, job: EnrichmentJob) -> EnrichmentResult:
        started = time.monotonic()
        known = dict(job.known)
        known.setdefault("company_name", job.company_name)
        known.setdefault("country", job.country)
        if job.city:
            known.setdefault("city", job.city)

        previous_level = compute_data_level(known)
        wanted = [f for f in (job.missing_fields or list(ENRICHABLE_FIELDS)) if not known.get(f)]

        filled: dict[str, FieldEvidence] = {}
        conflicts: list[FieldConflict] = []
        pages_read: list[str] = []
        queries_used: list[str] = []
        notes: list[str] = []
        identity_evidence: list[str] = []
        identity_confidence = 0.0
        identity_accepted = False
        collected_texts: list[tuple[str, str]] = []  # (url, text)

        def remaining() -> list[str]:
            return [f for f in wanted if f not in filled and not known.get(f)]

        # 1. Determine official website candidates
        candidate_urls: list[str] = []
        known_website = known.get("website") or (f"https://{known['domain']}" if known.get("domain") else None)
        if known_website:
            candidate_urls.append(str(known_website))

        # 2. Search SearXNG if we have no website or still need discovery
        if not candidate_urls and remaining():
            city_part = f' "{job.city}"' if job.city else ""
            search_queries = [
                f'"{job.company_name}"{city_part} {job.country}',
                f'"{job.company_name}" {job.country} official site',
            ][: self.max_queries_per_lead]
            for q in search_queries:
                queries_used.append(q)
                resp = self.search_tool.search(q)
                if resp.unavailable:
                    notes.append(f"search_unavailable: {resp.error}")
                    break
                for hit in resp.hits:
                    if _is_official_candidate(hit.url) and hit.url not in candidate_urls:
                        candidate_urls.append(hit.url)
                if len(candidate_urls) >= 3:
                    break

        # 3. Fetch official website candidates & run deterministic structured extraction
        for site_url in candidate_urls[:2]:
            page = self.fetcher.fetch(site_url, country=job.country)
            if page.blocked or page.error or not page.text:
                if page.blocked:
                    notes.append(f"site_blocked: {site_url}")
                continue

            accepted, conf, ev = verify_identity(known, page.final_url, page.text, page.structured)
            if not accepted and not known_website:
                if conf > identity_confidence:
                    identity_confidence = conf
                    identity_evidence = ev
                continue

            identity_accepted = True
            identity_confidence = max(identity_confidence, conf if conf > 0 else 0.7)
            identity_evidence = list(dict.fromkeys(identity_evidence + ev))
            pages_read.append(page.final_url)
            collected_texts.append((page.final_url, page.text))

            # Record website/domain if recovered
            norm_site = normalize_field("website", page.final_url)
            norm_dom = normalize_field("domain", page.final_url)
            discovered: dict[str, FieldEvidence] = {}
            if norm_site and "website" in remaining():
                discovered["website"] = FieldEvidence(value=norm_site, source_url=page.final_url, confidence=identity_confidence, method="search")
            if norm_dom and "domain" in remaining():
                discovered["domain"] = FieldEvidence(value=norm_dom, source_url=page.final_url, confidence=identity_confidence, method="search")

            for field, raw_val in page.structured.items():
                if field not in wanted:
                    continue
                norm_val = normalize_field(field, raw_val, country=job.country, company_name=job.company_name)
                if norm_val:
                    discovered[field] = FieldEvidence(
                        value=norm_val,
                        source_url=page.final_url,
                        snippet=raw_val[:200],
                        confidence=0.88,
                        method="structured",
                    )
            _merge_evidence(filled, conflicts, known, discovered)

            # Follow up to max_pages_per_site - 1 about/contact pages if fields remain
            for sub_url in page.contact_links[: max(0, self.max_pages_per_site - 1)]:
                if not remaining():
                    break
                sub = self.fetcher.fetch(sub_url, country=job.country)
                if sub.blocked or sub.error or not sub.text:
                    continue
                pages_read.append(sub.final_url)
                collected_texts.append((sub.final_url, sub.text))
                sub_items: dict[str, FieldEvidence] = {}
                for field, raw_val in sub.structured.items():
                    if field not in wanted:
                        continue
                    norm_val = normalize_field(field, raw_val, country=job.country, company_name=job.company_name)
                    if norm_val:
                        sub_items[field] = FieldEvidence(
                            value=norm_val,
                            source_url=sub.final_url,
                            snippet=raw_val[:200],
                            confidence=0.88,
                            method="structured",
                        )
                _merge_evidence(filled, conflicts, known, sub_items)
            break

        # 4. Bounded LLM extraction on official site text for remaining gaps
        if collected_texts and remaining() and self.extractor.available:
            combined_url = collected_texts[0][0]
            combined_text = "\n\n---\n\n".join(txt[:2500] for _, txt in collected_texts)
            extracted = self.extractor.extract(
                job.company_name,
                job.country,
                remaining(),
                combined_text,
                combined_url,
                method="llm",
            )
            _merge_evidence(filled, conflicts, known, extracted)

        # 5. Isolated Facebook fallback (circuit-breaker protected) if fields are still missing
        if remaining() and len(queries_used) < self.max_queries_per_lead:
            social_res, social_queries = self.social_tool.lookup(
                job.company_name,
                country=job.country,
                city=job.city,
            )
            queries_used.extend(social_queries)
            if social_res.skipped_reason:
                notes.append(f"social_skipped: {social_res.skipped_reason}")
            elif social_res.url and social_res.text:
                pages_read.append(social_res.url)
                identity_accepted = True
                identity_confidence = max(identity_confidence, 0.72)
                if self.extractor.available:
                    social_extracted = self.extractor.extract(
                        job.company_name,
                        job.country,
                        remaining(),
                        social_res.text,
                        social_res.url,
                        method="social",
                    )
                    _merge_evidence(filled, conflicts, known, social_extracted)

        # 6. Compute final state and tier promotion
        merged_record = {**known, **{k: v.value for k, v in filled.items()}}
        new_level = compute_data_level(merged_record)
        still_missing = remaining()

        if filled and not still_missing:
            status = "enriched"
        elif filled:
            status = "partial"
        elif identity_evidence and not identity_accepted:
            status = "ambiguous"
        else:
            status = "not_found"

        result = EnrichmentResult(
            company_id=job.company_id,
            company_key=job.company_key,
            status=status,
            identity_confidence=round(identity_confidence, 3),
            identity_evidence=identity_evidence,
            filled=filled,
            conflicts=conflicts,
            still_missing=still_missing,
            pages_read=pages_read,
            queries_used=queries_used,
            seconds=round(time.monotonic() - started, 3),
            previous_level=previous_level,
            new_level=new_level,
            notes=notes,
        )

        if not job.dry_run:
            self.writer.write(job, result)
        return result
