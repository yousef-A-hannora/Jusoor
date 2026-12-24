"""Deterministic per-company enrichment state machine."""

import re
import time
from typing import Any

from agents.enricher.extractor import LLMFieldExtractor
from agents.enricher.identity import is_hit_relevant, score_name_similarity, verify_identity
from agents.enricher.tools.fetcher import FetchedPage, PoliteFetcher
from agents.enricher.tools.normalize import (
    PHONE_RULES,
    compute_data_level,
    extract_contacts_from_text,
    normalize_domain,
    normalize_field,
    normalize_phone,
)
from agents.enricher.tools.search import SKIP_OFFICIAL_HOSTS, SearchHit, SearxngSearchTool
from agents.enricher.tools.social import SKIP_FB_PATHS, FacebookLookupTool, SocialCandidate
from agents.enricher.tools.writer import DryRunWriter, ResultWriter
from shared.schemas.enrichment_schemas import (
    ENRICHABLE_FIELDS,
    EnrichmentJob,
    EnrichmentResult,
    FieldConflict,
    FieldEvidence,
)

DIRECTORY_HOSTS = {
    "yello.ae", "yello.sa", "yello.eg", "yello.kw", "yellowpages.com.eg", "yellowpages.ae",
    "yellowpages.com.sa", "yellowpages.com", "zavis.ai", "kompass.com", "europages.co.uk",
    "europages.com", "dnb.com", "zoominfo.com", "rocketreach.co", "crunchbase.com",
    "bloomberg.com", "owler.com", "clutch.co", "goodfirms.co", "2gis.ae", "2gis.com",
    "hotfrog.com", "hotfrog.ae", "manta.com", "exporthub.com", "arabianlocal.com",
    "connect2middleeast.com", "egypt-business.com", "daleeli.com", "saudidir.com",
    "magicpin.com", "opencorpdata.com", "opendatalei.com", "restaurantguru.com",
    "britannica.com", "findinegypt.com", "reviewsaudi.com", "luxoregypthotels.com",
    "talabat.com", "factorya.net", "infobel.com", "mideastarchives.biz", "zhihu.com",
    "poki.com", "crazygames.com", "stackoverflow.com", "prixo.ai", "maps.yango.com",
    "masjid4all.com", "yandex.com", "daleli.sa", "lei-lookup.com", "cybo.com",
    "tripadvisor.in", "daleeeel.com", "kuwaitlocal.com", "enfsolar.com",
    "wanderlog.com", "dlilae.com", "drgalen.org", "arabsouqna.com", "arabay.online",
    "carwashesnearme.ae", "top-rated.online", "findglocal.com", "haiuae.com",
    "dubaicompanieslist.com", "fresha.com", "g.page", "kuwait.tl", "atliqsa.com",
    "emiratesbz.com", "wheree.com", "jooble.org", "pricena.com",
}
DIRECTORY_PATH_RE = re.compile(
    r"/(directory|listings?|companies|business-directory|yellowpages|hospitals|lei|maps/org|record|advertisements)/",
    re.I,
)


FOREIGN_SCRIPT_RE = re.compile(
    r"[\u0102\u0103\u0110\u0111\u0128\u0129\u0168\u0169\u01A0\u01A1\u01AF\u01B0"  # Vietnamese
    r"\u1EA0-\u1EF9"  # Vietnamese extended diacritics
    r"\u0400-\u04FF"  # Cyrillic
    r"\u4E00-\u9FFF"  # CJK
    r"\uAC00-\uD7AF"  # Hangul
    r"\u0E00-\u0E7F]"  # Thai
)


def _has_foreign_script(text: str | None) -> bool:
    """True when text contains scripts unexpected for EG/SA/AE/KW (e.g. expired/hijacked Vietnamese domain)."""
    return bool(text and len(FOREIGN_SCRIPT_RE.findall(text)) >= 2)


COUNTRY_NAMES: dict[str, str] = {
    "EG": "Egypt",
    "SA": "Saudi Arabia",
    "AE": "UAE",
    "KW": "Kuwait",
    "BH": "Bahrain",
    "QA": "Qatar",
    "OM": "Oman",
    "JO": "Jordan",
}


def _extract_bilingual_alias(company_name: str, hits: list[SearchHit]) -> str | None:
    """Pull a Latin alias paired with an Arabic name in search titles/snippets (e.g. 'Tabla w Argileh طبلة وارجيلة')."""
    if not re.search(r"[\u0600-\u06FF]", company_name or ""):
        return None
    for h in hits:
        text = f"{h.title} {h.snippet}"
        # Pattern: "<Latin 2-4 words> <Arabic>" or "<Arabic> <Latin 2-4 words>"
        m = re.search(r"([A-Za-z][A-Za-z0-9&.'\-]{1,}(?:\s+[A-Za-z][A-Za-z0-9&.'\-]{0,}){1,3})\s+[\u0600-\u06FF]", text)
        if m:
            alias = m.group(1).strip(" -|.,")
            low = alias.lower()
            if len(alias) >= 4 and not any(b in low for b in ("facebook", "restaurant", "menu", "review", "photos", "see ", "offers", "located")):
                return alias
    return None


def _phone_contradicts_country(phone: str | None, country: str | None) -> bool:
    """True when an explicit international phone code clearly belongs to a different country."""
    if not phone or not country:
        return False
    cc = country.upper()
    rule = PHONE_RULES.get(cc)
    if not rule:
        return False
    expected_code = rule[0]
    digits = re.sub(r"\D", "", str(phone))
    if not phone.startswith("+") or len(digits) < 9:
        return False
    return not digits.startswith(expected_code)


def _is_official_candidate(url: str) -> bool:
    domain = normalize_domain(url)
    if not domain:
        return False
    blocked = SKIP_OFFICIAL_HOSTS | DIRECTORY_HOSTS
    if any(domain == h or domain.endswith("." + h) for h in blocked):
        return False
    if DIRECTORY_PATH_RE.search(url):
        return False
    return True


def _site_country_conflict(page: FetchedPage, country: str) -> bool:
    phone = normalize_phone(page.structured.get("phone"), country=country)
    return _phone_contradicts_country(phone, country)


def _merge_evidence(
    target: dict[str, FieldEvidence],
    conflicts: list[FieldConflict],
    known: dict[str, Any],
    new_items: dict[str, FieldEvidence],
    notes: list[str],
) -> None:
    for field, evidence in new_items.items():
        if field == "phone" and _phone_contradicts_country(evidence.value, known.get("country")):
            notes.append(f"phone_country_mismatch: {evidence.source_url}")
            continue
        if field in ("website", "domain") and not _is_official_candidate(evidence.value):
            notes.append(f"unofficial_site: {evidence.source_url}")
            continue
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
        rejected_domains: set[str] = set()

        def remaining() -> list[str]:
            return [f for f in wanted if f not in filled and not known.get(f)]

        # 1. Determine official website candidates & 2-bucket evidence pool
        candidate_urls: list[str] = []
        evidence_hits: list[SearchHit] = []
        discovered_fb_cands: list[SocialCandidate] = []
        seen_evidence_urls: set[str] = set()
        seen_fb_urls: set[str] = set()
        known_website = known.get("website") or (f"https://{known['domain']}" if known.get("domain") else None)
        if known_website and _is_official_candidate(str(known_website)):
            candidate_urls.append(str(known_website))
        else:
            known_website = None

        # 2. Search SearXNG if we have no website or still need discovery
        country_label = COUNTRY_NAMES.get(job.country.upper(), job.country)
        if not candidate_urls and remaining():
            query_name = re.split(r"\s*[|–—]\s*", job.company_name)[0].strip() or job.company_name
            city_part = f' "{job.city}"' if job.city else ""
            search_queries = [
                f'"{query_name}"{city_part} {country_label}',
                f"{query_name} {job.city or country_label}",
            ][: self.max_queries_per_lead]
            for q in search_queries:
                queries_used.append(q)
                resp = self.search_tool.search(q)
                if resp.unavailable:
                    notes.append(f"search_unavailable: {resp.error}")
                    break
                for hit in resp.hits:
                    # Bucket C: always keep Facebook pages for the LLM judge even on Arabic<->Latin script mismatch
                    if "facebook.com/" in hit.url.lower() and not SKIP_FB_PATHS.search(hit.url):
                        if hit.url not in seen_fb_urls:
                            seen_fb_urls.add(hit.url)
                            fb_title = hit.title.split("|")[0].strip()
                            fb_score = score_name_similarity(query_name, fb_title)
                            if job.city and job.city.lower() in f"{fb_title} {hit.snippet}".lower():
                                fb_score = min(100.0, fb_score + 4.0)
                            discovered_fb_cands.append(
                                SocialCandidate(url=hit.url, title=fb_title, snippet=hit.snippet, score=fb_score)
                            )
                    if not is_hit_relevant(query_name, hit.title, hit.snippet):
                        continue
                    # Bucket B: keep all relevant directory/map/social snippets as evidence (never as website/domain)
                    if hit.snippet and hit.url not in seen_evidence_urls:
                        seen_evidence_urls.add(hit.url)
                        evidence_hits.append(hit)
                    # Bucket A: strictly official website candidates only
                    if _is_official_candidate(hit.url) and hit.url not in candidate_urls:
                        candidate_urls.append(hit.url)
                if len(candidate_urls) >= 2 and len(evidence_hits) >= 4:
                    break

            # Fix #3: chain a bilingual alias (e.g. Arabic -> Latin "Tabla w Argileh") if found in snippets
            alias = _extract_bilingual_alias(job.company_name, evidence_hits)
            if alias and alias.lower() not in query_name.lower():
                q_alias = f"{alias} {country_label}"
                queries_used.append(q_alias)
                resp_a = self.search_tool.search(q_alias)
                if not resp_a.unavailable:
                    for hit in resp_a.hits:
                        if "facebook.com/" in hit.url.lower() and not SKIP_FB_PATHS.search(hit.url):
                            if hit.url not in seen_fb_urls:
                                seen_fb_urls.add(hit.url)
                                fb_title = hit.title.split("|")[0].strip()
                                fb_score = score_name_similarity(alias, fb_title)
                                discovered_fb_cands.append(
                                    SocialCandidate(url=hit.url, title=fb_title, snippet=hit.snippet, score=fb_score)
                                )
                        if not is_hit_relevant(alias, hit.title, hit.snippet):
                            continue
                        if hit.snippet and hit.url not in seen_evidence_urls:
                            seen_evidence_urls.add(hit.url)
                            evidence_hits.append(hit)
                        if _is_official_candidate(hit.url) and hit.url not in candidate_urls:
                            candidate_urls.append(hit.url)

        # 3. Fetch official website candidates & run deterministic structured extraction
        for site_url in candidate_urls[:2]:
            page = self.fetcher.fetch(site_url, country=job.country)
            if page.blocked or page.error or not page.text:
                if page.blocked:
                    notes.append(f"site_blocked: {site_url}")
                continue

            if not _is_official_candidate(page.final_url):
                notes.append(f"unofficial_site: {page.final_url}")
                continue
            if _site_country_conflict(page, job.country) and not known_website:
                notes.append(f"site_country_mismatch: {page.final_url}")
                continue
            accepted, conf, ev = verify_identity(known, page.final_url, page.text, page.structured)
            structured_blob = f"{page.structured.get('company_name', '')} {page.structured.get('description', '')}"
            non_domain_signals = [e for e in ev if not e.startswith("domain matches")]
            is_expired_or_hijacked = _has_foreign_script(structured_blob) or (
                bool(known_website) and not non_domain_signals
            )
            if is_expired_or_hijacked:
                bad_dom = normalize_domain(page.final_url)
                if bad_dom:
                    rejected_domains.add(bad_dom)
                notes.append(f"website_mismatch: {page.final_url}")
                continue
            if not accepted:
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
            _merge_evidence(filled, conflicts, known, discovered, notes)

            # Follow up to max_pages_per_site - 1 unique about/contact pages if fields remain
            seen_urls = {p.rstrip("/").lower() for p in pages_read}
            for sub_url in page.contact_links[: max(0, self.max_pages_per_site - 1)]:
                if not remaining():
                    break
                norm_sub = sub_url.split("#")[0].rstrip("/").lower()
                if norm_sub in seen_urls:
                    continue
                seen_urls.add(norm_sub)
                sub = self.fetcher.fetch(sub_url, country=job.country)
                if sub.blocked or sub.error or not sub.text:
                    continue
                if normalize_domain(sub.final_url) != norm_dom:
                    notes.append(f"contact_redirect: {sub.final_url}")
                    continue
                norm_final = sub.final_url.split("#")[0].rstrip("/").lower()
                if norm_final in seen_urls and norm_final != norm_sub:
                    continue
                seen_urls.add(norm_final)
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
                _merge_evidence(filled, conflicts, known, sub_items, notes)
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
            _merge_evidence(filled, conflicts, known, extracted, notes)

        # 5. Isolated Facebook fallback (circuit-breaker protected) if fields are still missing
        # Progressively chain EVERYTHING discovered so far (website, domain, phone, city, address) into FB lookup!
        if remaining() and (len(queries_used) < self.max_queries_per_lead or discovered_fb_cands):
            enriched_context = {**known, **{k: v.value for k, v in filled.items()}}
            # Never chain an expired/hijacked domain into `site:facebook.com "<domain>"`
            if rejected_domains and normalize_domain(enriched_context.get("domain")) in rejected_domains:
                enriched_context.pop("domain", None)
                enriched_context.pop("website", None)
            effective_city = enriched_context.get("city") or job.city
            try:
                social_res, social_queries = self.social_tool.lookup(
                    job.company_name,
                    country=job.country,
                    city=effective_city,
                    known=enriched_context,
                    extra_candidates=discovered_fb_cands,
                )
            except TypeError:
                social_res, social_queries = self.social_tool.lookup(
                    job.company_name,
                    country=job.country,
                    city=effective_city,
                    known=enriched_context,
                )
            queries_used.extend(social_queries)
            if social_res.skipped_reason:
                notes.append(f"social_skipped: {social_res.skipped_reason}")
            elif social_res.url and social_res.text:
                # Deterministic regex pre-extraction on FB text (saves LLM tokens)
                regex_contacts = extract_contacts_from_text(social_res.text, country=job.country)
                fb_phone = regex_contacts.get("phone")
                # Reject clear cross-country wrong-business matches (e.g. Florida +1 shop for a Riyadh SA record)
                if fb_phone and _phone_contradicts_country(fb_phone, job.country):
                    notes.append(f"social_skipped: country_mismatch ({fb_phone} != {job.country})")
                else:
                    pages_read.append(social_res.url)
                    identity_accepted = True
                    identity_confidence = max(identity_confidence, 0.72)
                    social_pre: dict[str, FieldEvidence] = {}
                    for field, val in regex_contacts.items():
                        if field in remaining():
                            social_pre[field] = FieldEvidence(
                                value=val,
                                source_url=social_res.url,
                                snippet=val,
                                confidence=0.82,
                                method="social",
                            )
                    if social_pre:
                        _merge_evidence(filled, conflicts, known, social_pre, notes)
                    if remaining() and self.extractor.available:
                        social_extracted = self.extractor.extract(
                            job.company_name,
                            job.country,
                            remaining(),
                            social_res.text,
                            social_res.url,
                            method="social",
                        )
                        _merge_evidence(filled, conflicts, known, social_extracted, notes)

                    # Reverse chaining: if Facebook discovered a brand-new official website and fields remain,
                    # fetch that website once to pick up structured contacts/description.
                    fb_site = (filled.get("website").value if filled.get("website") else None)
                    if (
                        fb_site
                        and remaining()
                        and _is_official_candidate(fb_site)
                        and fb_site not in pages_read
                        and all(normalize_domain(fb_site) != normalize_domain(p) for p in pages_read)
                    ):
                        site_page = self.fetcher.fetch(fb_site, country=job.country)
                        if not site_page.blocked and not site_page.error and site_page.text:
                            if (
                                _site_country_conflict(site_page, job.country)
                                or not _is_official_candidate(site_page.final_url)
                                or not verify_identity(known, site_page.final_url, site_page.text, site_page.structured)[0]
                            ):
                                notes.append(f"website_mismatch: {site_page.final_url}")
                                filled.pop("website", None)
                                if "domain" in filled and filled["domain"].value == normalize_domain(fb_site):
                                    filled.pop("domain")
                            else:
                                pages_read.append(site_page.final_url)
                                site_items: dict[str, FieldEvidence] = {}
                                for field, raw_val in site_page.structured.items():
                                    if field not in wanted:
                                        continue
                                    norm_val = normalize_field(field, raw_val, country=job.country, company_name=job.company_name)
                                    if norm_val:
                                        site_items[field] = FieldEvidence(
                                            value=norm_val,
                                            source_url=site_page.final_url,
                                            snippet=raw_val[:200],
                                            confidence=0.88,
                                            method="structured",
                                        )
                                _merge_evidence(filled, conflicts, known, site_items, notes)

        # 5.5. Bucket B Evidence Pool: extract non-website fields from relevant directory/map/social snippets
        # (Zero extra browser launches; strictly NEVER fills `website` or `domain` from directories!)
        non_site_remaining = [f for f in remaining() if f not in ("website", "domain")]
        if non_site_remaining and evidence_hits:
            top_hits = evidence_hits[:5]
            evidence_blob = "\n".join(
                f"Source: {h.url}\nTitle: {h.title}\nSnippet: {h.snippet}"
                for h in top_hits
            )
            primary_ev_url = top_hits[0].url
            # First pull phone/email deterministically from snippets (0 tokens)
            snippet_contacts = extract_contacts_from_text(evidence_blob, country=job.country)
            snippet_pre: dict[str, FieldEvidence] = {}
            for field in ("phone", "email"):
                val = snippet_contacts.get(field)
                if val and field in non_site_remaining:
                    # Attribute to the specific hit that contained the contact when possible
                    hit_url = next(
                        (h.url for h in top_hits if val[-7:] in re.sub(r"\D", "", h.snippet) or val in h.snippet.lower()),
                        primary_ev_url,
                    )
                    snippet_pre[field] = FieldEvidence(
                        value=val,
                        source_url=hit_url,
                        snippet=val,
                        confidence=0.80,
                        method="search_snippets",
                    )
            if snippet_pre:
                _merge_evidence(filled, conflicts, known, snippet_pre, notes)
                identity_accepted = True
                identity_confidence = max(identity_confidence, 0.72)

            # One compact LLM call for remaining non-website fields (description, industry, address, city)
            still_non_site = [f for f in remaining() if f not in ("website", "domain")]
            if still_non_site and self.extractor.available:
                snippet_extracted = self.extractor.extract(
                    job.company_name,
                    job.country,
                    still_non_site,
                    evidence_blob,
                    primary_ev_url,
                    method="search_snippets",
                )
                if snippet_extracted:
                    _merge_evidence(filled, conflicts, known, snippet_extracted, notes)
                    identity_accepted = True
                    identity_confidence = max(identity_confidence, 0.72)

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
