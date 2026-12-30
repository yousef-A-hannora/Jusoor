"""Deterministic per-company enrichment state machine."""

import re
import time
from typing import Any
from urllib.parse import urlsplit

from agents.enricher.extractor import LLMFieldExtractor
from agents.enricher.identity import clean_company_name, is_hit_relevant, mentions_city, score_name_similarity, verify_identity
from agents.enricher.tools.fetcher import FetchedPage, PoliteFetcher
from agents.enricher.tools.normalize import (
    PHONE_RULES,
    phone_candidates,
    EMAIL_IN_TEXT,
    normalize_email,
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
    "uaebusinessgate.ae", "dictionary.cambridge.org", "saudistudios.com", "kandal.sa",
    "tripadvisor.com", "tripadvisor.com.eg", "tripadvisor.com.au", "foursquare.com",
    "haraj.com.sa", "dubaipicks.top",
    "yalqa.com", "washokujob.com", "arablocal.com", "mapcarta.com", "findhealthclinics.org",
    "therapr.com", "citysearch.ae", "directmap.info", "wiktionary.org",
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


def source_group(url: str) -> str:
    """Group subdomains conservatively, including common regional second-level suffixes."""
    host = normalize_domain(url)
    if not host:
        return ""
    parts = host.split(".")
    depth = 3 if len(parts[-1]) == 2 and parts[-2] in {"com", "org", "net", "co", "edu", "gov"} else 2
    return ".".join(parts[-depth:])


def brand_domain(host: str, company_name: str, alias: str | None = None) -> bool:
    brand = source_group(host).split(".")[0].replace("-", "")
    for name in (company_name, alias):
        if name:
            compact = re.sub(r"[^a-z0-9]", "", clean_company_name(name))
            if len(brand) >= 4 and len(compact) >= 4 and (
                compact == brand or compact.startswith(brand) and len(brand) >= 0.6 * len(compact)
                or brand.startswith(compact) and brand[len(compact):] in {"eg", "ae", "kw", "sa", "uae", "ksa"}
            ):
                return True
    return False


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


def _branch_phone(text: str, country: str, city: str | None) -> str | None:
    """Only replace a foreign headquarters number with a unique local branch contact."""
    code = PHONE_RULES.get(country, ("", ()))[0]
    if not city or not code:
        return None
    numbers = {
        phone for phone in phone_candidates(text, country)
        if phone.startswith("+" + code)
    }
    if len(numbers) == 1 and mentions_city(city, text):
        return next(iter(numbers))
    return None


def _follow_up_queries(
    gaps: set[str], facts: dict[str, Any], query_name: str, alias: str | None,
    country_label: str, city_part: str, excluded_domains: set[str], needs_context: bool,
    branch_conflict: bool = False,
) -> list[str]:
    """Prefer searches anchored to a known phone or site, then vary language and intent."""
    domain = normalize_domain(facts.get("domain") or facts.get("website"))
    name = alias or query_name
    queries = []
    if gaps & {"phone", "email"} and domain and domain not in excluded_domains:
        queries.append(f'site:{domain} (contact OR "اتصل بنا")')
    if "phone" in gaps:
        if branch_conflict and city_part and facts.get("country") in PHONE_RULES:
            code = PHONE_RULES[facts["country"]][0]
            queries.append(f'"{name}"{city_part} "+{code}" contact')
        queries.extend([
            f'"{name}" {country_label} "WhatsApp"',
            f'"{query_name}"{city_part} (تليفون OR جوال OR رقم)',
            f'"{name}" {country_label} telephone contact',
        ])
    if "email" in gaps:
        if facts.get("phone"):
            queries.insert(0, f'"{facts["phone"]}" "{name}" email')
        queries.append(f'"{name}" {country_label} "email" -site:facebook.com')
    if needs_context:
        if gaps & {"industry", "description"}:
            queries.append(f'"{name}" {country_label} (services OR products OR خدمات)')
        if gaps & {"city", "address"}:
            queries.append(f'"{name}" {country_label} (address OR عنوان)')
    return queries


def _rank_contacts(
    hits: list[SearchHit], targeted_hits: list[SearchHit], country: str, city: str | None,
    fields: set[str], unconfirmed: dict[tuple[str, str], set[str]],
) -> tuple[dict[str, FieldEvidence], set[str]]:
    """Deduplicate votes by source group. Extra contact queries need corroboration."""
    government = {"AE": "gov.ae", "EG": "gov.eg", "KW": "gov.kw", "SA": "gov.sa"}.get(country)
    votes = {}
    for index, hit in enumerate(hits + targeted_hits):
        group = source_group(hit.url)
        if not group:
            continue
        host = normalize_domain(hit.url)
        official = bool(government and host.endswith("." + government))
        local = bool(city and city.casefold() in (hit.title + " " + hit.snippet).casefold())
        values = {
            "phone": phone_candidates(hit.snippet, country),
            "email": (normalize_email(v) for v in EMAIL_IN_TEXT.findall(hit.snippet)),
        }
        for field in fields:
            for value in values[field]:
                if not value or (field == "phone" and _phone_contradicts_country(value, country)):
                    continue
                hosts = votes.setdefault((field, value), {})
                rank = (official, index < len(hits), local)
                if group not in hosts or rank > hosts[group][0]:
                    hosts[group] = (rank, hit)
    confirmed = {}
    tied = set()
    for field in fields:
        choices = []
        for (key, value), hosts in votes.items():
            if key != field:
                continue
            (official, primary, local), hit = max(hosts.values(), key=lambda pair: pair[0])
            support = len(hosts.keys() | unconfirmed.get((key, value), set()))
            if support < 2 and not official and not primary:
                continue
            choices.append(((official, support, local), value, hit))
        choices.sort(key=lambda choice: choice[0], reverse=True)
        if not choices:
            continue
        if len(choices) > 1 and choices[0][0] == choices[1][0]:
            tied.add(field)
            continue
        _, value, hit = choices[0]
        confirmed[field] = FieldEvidence(
            value=value, source_url=hit.url, snippet=hit.snippet[:300], confidence=0.8, method="search_snippets",
        )
    return confirmed, tied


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
        max_queries_per_lead: int = 12,
    ):
        self.search_tool = search_tool
        self.fetcher = fetcher
        self.social_tool = social_tool
        self.extractor = extractor
        self.writer = writer or DryRunWriter()
        self.max_pages_per_site = max_pages_per_site
        self.max_queries_per_lead = max(0, max_queries_per_lead)

    def enrich(self, job: EnrichmentJob) -> EnrichmentResult:
        started = time.monotonic()
        usage = self.extractor.session.usage
        usage.clear()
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
        sources: list[tuple[str, str, str]] = []  # (url, text, method)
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
        query_name = re.split(r"\s*[|–—]\s*", job.company_name)[0].strip() or job.company_name
        city_part = f' "{job.city}"' if job.city else ""
        alias = None

        def search_available():
            return len(queries_used) < self.max_queries_per_lead and not any(
                note.startswith("search_unavailable") for note in notes
            )

        if not candidate_urls and remaining():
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
            if search_available() and alias and alias.lower() not in query_name.lower():
                q_alias = f"{alias} {country_label}"
                queries_used.append(q_alias)
                resp_a = self.search_tool.search(q_alias)
                if resp_a.unavailable:
                    notes.append(f"search_unavailable: {resp_a.error}")
                else:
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

            # Prefer a brand-owned domain before spending the two site visits.
            candidate_urls.sort(key=lambda url: not brand_domain(url, query_name, alias))

        # Limit model input independently of deterministic contact discovery.
        for hit in evidence_hits[:5]:
            sources.append((hit.url, f"{hit.title}\n{hit.snippet}", "search_snippets"))

        # 3. Fetch official website candidates & run deterministic structured extraction
        unconfirmed_contacts = {}
        blocked_domains = set()
        def site_candidates():
            # Reaching the fallback means neither initial candidate was accepted.
            yield from candidate_urls[:2]
            if known_website or not search_available() or not {"website", "domain"}.intersection(remaining()):
                return
            if not evidence_hits and not candidate_urls:
                return
            query = f'"{alias or query_name}" {country_label} ("official website" OR "الموقع الرسمي")'
            queries_used.append(query)
            response = self.search_tool.search(query)
            if response.unavailable:
                notes.append(f"search_unavailable: {response.error}")
                return
            fresh = []
            for hit in response.hits:
                if not is_hit_relevant(alias or query_name, hit.title, hit.snippet):
                    continue
                if hit.snippet and hit.url not in seen_evidence_urls:
                    evidence_hits.append(hit)
                    seen_evidence_urls.add(hit.url)
                if (_is_official_candidate(hit.url) and hit.url not in candidate_urls[:2]
                        and hit.url not in fresh and brand_domain(hit.url, query_name, alias)):
                    fresh.append(hit.url)
            candidate_urls.extend(url for url in fresh if url not in candidate_urls)
            yield from fresh[:2]

        attempted_sites = set()
        verified_site = None

        def visit_sites(urls):
            nonlocal identity_accepted, identity_confidence, identity_evidence, verified_site
            for site_url in urls:
                if verified_site or len(attempted_sites) >= 6:
                    return
                key = site_url.split("#")[0].rstrip("/")
                if key in attempted_sites:
                    continue
                if normalize_domain(site_url) in blocked_domains:
                    continue
                attempted_sites.add(key)
                page = self.fetcher.fetch(site_url, country=job.country)
                if page.blocked or page.error or not page.text:
                    if page.blocked:
                        blocked_domains.add(normalize_domain(site_url))
                        notes.append(f"site_blocked: {site_url}")
                    else:
                        notes.append(f"site_unavailable: {site_url} ({page.error or page.status})")
                    continue

                if not _is_official_candidate(page.final_url):
                    notes.append(f"unofficial_site: {page.final_url}")
                    continue
                domain = normalize_domain(page.final_url)
                known_site = domain == normalize_domain(known_website)
                if _site_country_conflict(page, job.country):
                    local = _branch_phone(page.text, job.country, job.city)
                    if local:
                        page.structured = {**page.structured, "phone": local}
                    elif not known_site:
                        notes.append(f"site_country_mismatch: {page.final_url}")
                        continue
                accepted, conf, ev = verify_identity(known, page.final_url, page.text, page.structured)
                structured_blob = f"{page.structured.get('company_name', '')} {page.structured.get('description', '')}"
                non_domain_signals = [e for e in ev if not e.startswith("domain matches")]
                is_expired_or_hijacked = _has_foreign_script(structured_blob) or (
                    known_site and not non_domain_signals
                )
                if is_expired_or_hijacked:
                    bad_dom = normalize_domain(page.final_url)
                    if bad_dom:
                        rejected_domains.add(bad_dom)
                    notes.append(f"website_mismatch: {page.final_url}")
                    continue
                publisher = page.meta.get("og:site_name")
                publisher_mismatch = publisher and score_name_similarity(query_name, publisher) < 45
                matches_brand = brand_domain(page.final_url, query_name, alias)
                if not accepted and matches_brand and any(
                    signal.startswith(("structured name", "company name")) for signal in ev
                ):
                    # A district in the stored address can be more specific than the city.
                    district = str(known.get("address") or "").split(",")[0].strip()
                    if len(district) >= 6 and len(district.split()) >= 2 and mentions_city(district, page.text):
                        ev.append("address locality matches")
                        accepted, conf = True, 0.82
                    elif job.city and mentions_city(job.city, urlsplit(page.final_url).path):
                        ev.append("city matches page path")
                        accepted, conf = True, 0.82
                listing = re.search(r"/(?:co|profile|stores|author|vendor|business)/", page.final_url, re.I)
                if not known_site and not matches_brand and (
                    listing or publisher_mismatch
                    or not any(signal.startswith(("structured name", "phone matches")) for signal in ev)
                ):
                    notes.append(f"ownership_unconfirmed: {page.final_url}")
                    if accepted:
                        contacts = extract_contacts_from_text(page.text, country=job.country)
                        for field in ("phone", "email"):
                            raw = page.structured.get(field) or contacts.get(field)
                            if raw:
                                value = normalize_field(field, raw, country=job.country)
                                if value:
                                    unconfirmed_contacts.setdefault((field, value), set()).add(source_group(page.final_url))
                    continue
                if not accepted:
                    notes.append(f"identity_rejected: {page.final_url} ({', '.join(ev) or 'no signals'})")
                    if conf > identity_confidence:
                        identity_confidence = conf
                        identity_evidence = ev
                    continue

                verified_site = domain
                identity_accepted = True
                identity_confidence = max(identity_confidence, conf if conf > 0 else 0.7)
                identity_evidence = list(dict.fromkeys(identity_evidence + ev))
                pages_read.append(page.final_url)
                sources.insert(0, (page.final_url, page.text, "llm"))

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
                for field in discovered:
                    if field in filled and filled[field].method in ("search_snippets", "social"):
                        filled.pop(field)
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
                        notes.append(f"contact_unavailable: {sub_url} ({sub.error or sub.status})")
                        continue
                    if normalize_domain(sub.final_url) != norm_dom:
                        notes.append(f"contact_redirect: {sub.final_url}")
                        continue
                    norm_final = sub.final_url.split("#")[0].rstrip("/").lower()
                    if norm_final in seen_urls and norm_final != norm_sub:
                        continue
                    seen_urls.add(norm_final)
                    pages_read.append(sub.final_url)
                    sources.append((sub.final_url, sub.text, "llm"))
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

        def reconsider_sites(hits):
            if verified_site or not remaining():
                return
            for hit in hits:
                if (_is_official_candidate(hit.url) and hit.url not in candidate_urls
                        and brand_domain(hit.url, query_name, alias)):
                    candidate_urls.append(hit.url)
            visit_sites(url for url in candidate_urls if brand_domain(url, query_name, alias))

        visit_sites(site_candidates())
        reconsider_sites([])

        # Search for missing contacts independently of website ownership.
        contact_fields = {"phone", "email"}.intersection(remaining())
        targeted_hits = []

        def resolve_contacts():
            return _rank_contacts(
                evidence_hits, targeted_hits, job.country, job.city, contact_fields, unconfirmed_contacts,
            )

        contacts, tied = resolve_contacts()
        has_contact = any(known.get(k) or k in filled or k in contacts for k in ("phone", "email"))
        terms = ""
        if contact_fields and not has_contact:
            terms = "(phone OR WhatsApp OR هاتف OR واتساب)"
        elif "email" in contact_fields and "email" not in contacts:
            terms = "(email OR contact OR بريد)"
        if terms and search_available():
            query = f'"{query_name}"{city_part} {country_label} {terms}'
            queries_used.append(query)
            response = self.search_tool.search(query)
            if response.unavailable:
                notes.append(f"search_unavailable: {response.error}")
            else:
                targeted_hits = [hit for hit in response.hits if is_hit_relevant(query_name, hit.title, hit.snippet)]
                reconsider_sites(targeted_hits)
                contacts, tied = resolve_contacts()

        if contacts:
            _merge_evidence(filled, conflicts, known, contacts, notes)
            identity_accepted = True
            identity_confidence = max(identity_confidence, 0.72)

        # Only spend social queries on unresolved promotion requirements.
        missing = set(remaining())
        has_contact = any(known.get(k) or k in filled for k in ("phone", "email"))
        # With a contact in hand, prefer existing evidence for classification.
        # A sparse name/phone listing alone is not enough context.
        has_context = self.extractor.available and (
            any(method == "llm" and len(text.strip()) >= 200 for _, text, method in sources)
            or sum(len(h.snippet.strip()) >= 80 for h in evidence_hits[:5]) >= 2
        )
        needs_social = (
            not has_contact and bool(missing & {"phone", "email"})
        ) or (bool(missing & {"industry", "description"}) and not (has_contact and has_context))
        # Reserve headroom for field-specific searches after social discovery.
        budget = min(2, self.max_queries_per_lead - len(queries_used)) if search_available() else 0
        if needs_social and (budget > 0 or discovered_fb_cands):
            enriched_context = {**known, **{k: v.value for k, v in filled.items()}}
            # Never chain an expired/hijacked domain into `site:facebook.com "<domain>"`
            if rejected_domains and normalize_domain(enriched_context.get("domain")) in rejected_domains:
                enriched_context.pop("domain", None)
                enriched_context.pop("website", None)
            effective_city = enriched_context.get("city") or job.city
            social_hits = []
            social_res, social_queries = self.social_tool.lookup(
                job.company_name, country=job.country, city=effective_city,
                known=enriched_context, extra_candidates=discovered_fb_cands, max_queries=budget, search_hits=social_hits,
            )
            queries_used.extend(social_queries)
            if social_hits:
                # A social query may also return useful map or registry results.
                social_evidence = [hit for hit in social_hits if is_hit_relevant(query_name, hit.title, hit.snippet)
                                   and "facebook.com/" not in hit.url.lower()]
                evidence_hits.extend(social_evidence)
                reconsider_sites(social_evidence)
                for key in contacts:
                    if key in filled and filled[key].method == "search_snippets":
                        filled.pop(key)
                contacts, tied = resolve_contacts()
                _merge_evidence(filled, conflicts, known, contacts, notes)
                if contacts:
                    identity_accepted = True
                    identity_confidence = max(identity_confidence, 0.72)
            if social_res.skipped_reason:
                notes.append(f"social_skipped: {social_res.skipped_reason}")
            elif social_res.url and social_res.text:
                # Deterministic regex pre-extraction on FB text (saves LLM tokens)
                regex_contacts = extract_contacts_from_text(social_res.text, country=job.country)
                fb_phone = regex_contacts.get("phone")
                # Reject clear cross-country wrong-business matches (e.g. Florida +1 shop for a Riyadh SA record)
                if fb_phone and _phone_contradicts_country(fb_phone, job.country):
                    local = _branch_phone(social_res.text, job.country, job.city)
                    if local:
                        regex_contacts["phone"] = fb_phone = local
                if fb_phone and _phone_contradicts_country(fb_phone, job.country):
                    notes.append(f"social_skipped: country_mismatch ({fb_phone} != {job.country})")
                else:
                    pages_read.append(social_res.url)
                    identity_accepted = True
                    identity_confidence = max(identity_confidence, 0.72)
                    social_pre: dict[str, FieldEvidence] = {}
                    for field, val in regex_contacts.items():
                        if field in remaining() and field not in ("website", "domain"):
                            social_pre[field] = FieldEvidence(
                                value=val,
                                source_url=social_res.url,
                                snippet=val,
                                confidence=0.82,
                                method="social",
                            )
                    if social_pre:
                        _merge_evidence(filled, conflicts, known, social_pre, notes)
                    sources.append((social_res.url, social_res.text, "social"))

                    fb_site = regex_contacts.get("website")
                    if fb_site and remaining() and _is_official_candidate(fb_site):
                        visit_sites([fb_site])

        # Expand only for unresolved fields with evidence to build on. Two
        # consecutive searches without new relevant evidence end discovery.
        seen = {(hit.url, hit.snippet) for hit in evidence_hits + targeted_hits}
        stalled = 0
        while search_available() and stalled < 2 and (seen or pages_read or known_website):
            gaps = set(remaining())
            facts = {**known, **{key: item.value for key, item in filled.items()}}
            queries = _follow_up_queries(
                gaps, facts, query_name, alias, country_label, city_part,
                rejected_domains | blocked_domains, self.extractor.available and not has_context,
                branch_conflict=any("country_mismatch" in note for note in notes),
            )
            query = next((q for q in queries if q not in queries_used), None)
            if not query:
                break
            queries_used.append(query)
            response = self.search_tool.search(query)
            if response.unavailable:
                notes.append(f"search_unavailable: {response.error}")
                break
            fresh = []
            for hit in response.hits:
                if (hit.url, hit.snippet) in seen:
                    continue
                if not is_hit_relevant(alias or query_name, hit.title, hit.snippet):
                    continue
                seen.add((hit.url, hit.snippet))
                fresh.append(hit)
            if not fresh:
                stalled += 1
                continue
            reconsider_sites(fresh)
            targeted_hits.extend(fresh)
            updated, unresolved = resolve_contacts()
            for key in contact_fields & gaps:
                if key in updated:
                    _merge_evidence(filled, conflicts, known, {key: updated[key]}, notes)
                    tied.discard(key)
                elif key in unresolved:
                    tied.add(key)
            gained = gaps.difference(remaining())
            if gained:
                identity_accepted = True
                identity_confidence = max(identity_confidence, 0.72)
            if not has_context and self.extractor.available:
                best = max(fresh, key=lambda hit: len(hit.snippet))
                if len(best.snippet.strip()) >= 80:
                    sources.insert(0, (best.url, best.snippet, "search_snippets"))
                    has_context = True
            stalled = 0 if gained or any(
                extract_contacts_from_text(hit.snippet, country=job.country).keys() & gaps for hit in fresh
            ) else stalled + 1

        # Contacts and URLs require literal evidence. Avoid an LLM call for
        # contact-only gaps when no matching text can be present.
        for key in sorted(tied):
            if key not in filled:
                notes.append(f"contact_conflict: {key}")
        fields = [k for k in remaining() if k not in ("website", "domain") and k not in tied]
        if "email" in fields and not any("@" in text for _, text, _ in sources):
            fields.remove("email")
        if "phone" in fields and not any(sum(c.isdigit() for c in text) >= 8 for _, text, _ in sources):
            fields.remove("phone")
        if fields and sources and self.extractor.available:
            extracted = self.extractor.extract(job.company_name, job.country, fields, sources)
            before = len(filled)
            _merge_evidence(filled, conflicts, known, extracted, notes)
            if len(filled) > before:
                identity_accepted = True
                identity_confidence = max(identity_confidence, 0.72)

        if usage["rate_limits"] or usage["quota_skips"]:
            notes.append("llm_rate_limited")
        if usage["errors"]:
            notes.append("llm_error")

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
            llm_usage=dict(usage),
        )

        if not job.dry_run:
            self.writer.write(job, result)
        return result
