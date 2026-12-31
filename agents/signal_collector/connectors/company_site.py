"""Track B connector: official company newsroom/careers probe + bounded bilingual SearXNG fallback."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable
from urllib.parse import urljoin, urlparse

from agents.scorer.evidence import extract_domain, fold_text, has_arabic, normalize_website
from agents.scorer.live_search import _TIMING_KEYWORDS, collect_candidates
from agents.scorer.schemas import ScorerLeadInput
from agents.scorer.signals import contains_whole_phrase
from agents.signal_collector.connectors.jobs import (
    BURST_WINDOW_DAYS,
    MAX_POSTING_AGE_DAYS,
    extract_job_postings_jsonld,
    is_b2b_industrial_role,
)
from agents.signal_collector.connectors.rss_news import parse_feed_xml, strip_html
from agents.signal_collector.http import PoliteFetcher
from agents.signal_collector.matcher import CompanyTarget
from agents.signal_collector.verifier import RawCandidate
from shared import search_health

logger = logging.getLogger("jusoor.signal_collector.company_site")

DEFAULT_PROBE_PATHS: tuple[str, ...] = ("/news", "/press", "/media", "/careers", "/sitemap.xml")
_NEWS_LINK_RE = re.compile(
    r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>',
    re.IGNORECASE | re.DOTALL,
)
_NEWS_PATH_HINT = re.compile(
    r"(news|press|media|article|blog|announcement|expansion|launch|career|job|أخبار|اخبار|وظائف|توظيف)",
    re.IGNORECASE,
)
_FOLDED_TIMING = tuple(fold_text(k) for k in _TIMING_KEYWORDS if fold_text(k))

# Strict explicit URL date patterns only (YYYY-MM-DD, YYYY/MM/DD, YYYY-MM, YYYY/MM).
# Bare 4-digit years like `/news/new-line-2026` or `/vision-2030` are intentionally ignored.
_URL_YMD_RE = re.compile(r"(?<!\d)(20\d{2}|19\d{2})[-/](0?[1-9]|1[0-2])[-/](0?[1-9]|[12]\d|3[01])(?!\d)")
_URL_YM_SLASH_RE = re.compile(r"(?<!\d)(20\d{2}|19\d{2})/(0?[1-9]|1[0-2])(?=/|$)")
_URL_YM_DASH_RE = re.compile(r"(?<!\d)(20\d{2}|19\d{2})-(0[1-9]|1[0-2])(?!\d)")


def extract_url_date(url: str | None) -> date | None:
    """Extract explicit YYYY-MM-DD / YYYY/MM/DD / YYYY-MM / YYYY/MM dates from a URL path."""
    if not url:
        return None
    try:
        path = urlparse(str(url)).path or ""
    except ValueError:
        return None
    if not path:
        return None
    m = _URL_YMD_RE.search(path)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            pass
    for pattern in (_URL_YM_SLASH_RE, _URL_YM_DASH_RE):
        m = pattern.search(path)
        if m:
            try:
                return date(int(m.group(1)), int(m.group(2)), 1)
            except ValueError:
                pass
    return None


def extract_site_links(html_text: str, base_url: str, *, max_items: int = 8) -> list[dict[str, str]]:
    """Extract plausible recent news/press/career links from a company page."""
    if not html_text:
        return []
    base_dom = extract_domain(base_url) or ""
    seen: set[str] = set()
    items: list[dict[str, str]] = []
    for href, inner in _NEWS_LINK_RE.findall(html_text):
        full = urljoin(base_url, href.strip())
        parsed = urlparse(full)
        if parsed.scheme not in ("http", "https"):
            continue
        if base_dom and extract_domain(full) != base_dom:
            continue
        if full in seen or full.rstrip("/") == base_url.rstrip("/"):
            continue
        title = strip_html(inner)
        if len(title) < 12 or len(title) > 260:
            continue
        folded = fold_text(title)
        if not (_NEWS_PATH_HINT.search(parsed.path) or any(contains_whole_phrase(folded, k) for k in _FOLDED_TIMING)):
            continue
        seen.add(full)
        items.append({"url": full, "title": title, "text": title})
        if len(items) >= max_items:
            break
    return items


def bilingual_queries_for(company: CompanyTarget, max_queries: int = 2) -> list[str]:
    """Up to 2 focused queries (1 EN + 1 AR) per company.

    Note: `core.companies` has no separate `company_name_ar` column; when `company_name`
    itself is in Arabic script (or `company_name_ar` is set), the Arabic query uses it automatically.
    """
    name_en = company.company_name.strip()
    ar_candidate = (company.company_name_ar or "").strip()
    if not ar_candidate and has_arabic(name_en):
        ar_candidate = name_en
    name_ar = ar_candidate or name_en
    if not name_en:
        return []
    country = company.country.strip()
    queries = [
        f'"{name_en}" (expansion OR "new factory" OR "production line" OR tender OR RFQ OR hiring OR launch OR exhibition) {country}'.strip(),
        f'"{name_ar}" (توسع OR "مصنع جديد" OR "خط إنتاج" OR مناقصة OR استحواذ OR توظيف OR معرض OR إطلاق) {country}'.strip(),
    ]
    return [q for q in queries if q][: max(0, int(max_queries))]


def _default_searxng_fetch(base_url: str, query: str, timeout: float = 12.0) -> list[dict[str, Any]]:
    url = base_url.rstrip("/") + "/search?" + urllib.parse.urlencode({"q": query, "format": "json"})
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "JusoorSignalCollector/1.0", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    return list(payload.get("results") or [])


async def probe_company_site(
    company: CompanyTarget,
    fetcher: PoliteFetcher,
    *,
    max_items: int = 8,
    paths: tuple[str, ...] = DEFAULT_PROBE_PATHS,
    reference_date: date | None = None,
) -> list[RawCandidate]:
    """Probe the company's own /news, /press, /media, /careers, and /sitemap.xml honestly."""
    ref = reference_date or datetime.now(timezone.utc).date()
    site = normalize_website(company.website)
    if not site:
        return []
    origin = f"{urlparse(site).scheme}://{urlparse(site).netloc}"
    source = extract_domain(site) or urlparse(site).netloc
    candidates: list[RawCandidate] = []
    seen_urls: set[str] = set()

    for path in paths:
        if len(candidates) >= max_items:
            break
        target_url = origin + path
        res = await fetcher.fetch(target_url)
        # Fast-fail host-level network/block errors instead of burning 5x timeouts on dead sites.
        if res.outcome in ("timeout", "tls_error", "bot_blocked"):
            break
        if res.outcome != "ok" or not res.text:
            continue

        if path.endswith(".xml"):
            for item in parse_feed_xml(res.text, max_items=40):
                folded = fold_text(f"{item.title} {item.url}")
                if not (_NEWS_PATH_HINT.search(item.url) or any(contains_whole_phrase(folded, k) for k in _FOLDED_TIMING)):
                    continue
                if item.url in seen_urls:
                    continue
                seen_urls.add(item.url)
                candidates.append(RawCandidate(
                    company=company,
                    url=item.url,
                    title=item.title,
                    text=item.summary or item.title,
                    source=source,
                    source_kind="company_site",
                    published_text=item.published_text,
                    published_date=item.published_date,
                ))
                if len(candidates) >= max_items:
                    break
        else:
            if "career" in path.lower() or "job" in path.lower():
                jsonld_jobs = extract_job_postings_jsonld(res.text, res.final_url)
                valid_jobs: list[tuple[date | None, Any]] = []
                for jp in jsonld_jobs:
                    if not is_b2b_industrial_role(jp.title):
                        continue
                    jd = date.fromisoformat(jp.published_date) if jp.published_date else None
                    if jd is not None and (jd > ref + timedelta(days=1) or (ref - jd).days > MAX_POSTING_AGE_DAYS):
                        continue
                    valid_jobs.append((jd, jp))
                if valid_jobs:
                    valid_jobs.sort(key=lambda x: (1 if x[0] else 0, x[0].isoformat() if x[0] else ""), reverse=True)
                    newest_d = valid_jobs[0][0]
                    anchor = newest_d or ref
                    burst = [
                        (jd, jp) for jd, jp in valid_jobs
                        if jd is None or abs((anchor - jd).days) <= BURST_WINDOW_DAYS
                    ]
                    lead_job = burst[0][1]
                    recent_titles = list(dict.fromkeys(jp.title for _, jp in burst if jp.title))
                    if recent_titles and lead_job.url not in seen_urls:
                        seen_urls.add(lead_job.url)
                        shown = ", ".join(recent_titles[:6])
                        cnt = len(recent_titles)
                        role_word = "role" if cnt == 1 else "roles"
                        candidates.append(RawCandidate(
                            company=company,
                            url=lead_job.url,
                            title=f"{company.company_name}: Hiring {cnt} industrial/procurement {role_word}: {shown}"[:260],
                            text=f"Hiring {cnt} industrial/procurement {role_word}: {shown}."[:600],
                            source=source,
                            source_kind="company_site",
                            published_date=newest_d.isoformat() if newest_d else None,
                            default_signal_type="hiring",
                            role_hint="employer",
                        ))
                        if len(candidates) >= max_items:
                            break
                        continue
            for found in extract_site_links(res.text, res.final_url, max_items=max_items - len(candidates)):
                if found["url"] in seen_urls:
                    continue
                seen_urls.add(found["url"])
                pub_d = extract_url_date(found["url"])
                candidates.append(RawCandidate(
                    company=company,
                    url=found["url"],
                    title=found["title"],
                    text=found["text"],
                    source=source,
                    source_kind="company_site",
                    published_date=pub_d.isoformat() if pub_d else None,
                ))
    return candidates


async def search_searxng_fallback(
    company: CompanyTarget,
    *,
    base_url: str | None = None,
    search_fetcher: Callable[[str], list[dict[str, Any]]] | None = None,
    turn: Callable[[str], Any] | None = None,
    max_queries: int = 2,
) -> tuple[list[RawCandidate], bool]:
    """Bounded bilingual SearXNG fallback (max 2 queries) paced through work.limits('search')."""
    queries = bilingual_queries_for(company, max_queries=max_queries)
    if not queries:
        return [], True

    target_url = base_url or os.getenv("JUSOOR_SEARXNG_URL", "http://127.0.0.1:8888")
    if search_fetcher is None and await asyncio.to_thread(search_health.problem, target_url):
        return [], True      # the check of the company counts without a search, else it is read again every few minutes
    leads_to_match = [
        ScorerLeadInput(
            company_id=company.company_key,
            company_name=company.company_name,
            country=company.country,
            city=company.city,
            domain=company.domain,
            website=company.website,
            description=company.company_name,
        )
    ]
    # Note: core.companies has no company_name_ar column; when company_name_ar is supplied on
    # CompanyTarget and differs from company_name, match results against both names.
    ar_name = (company.company_name_ar or "").strip()
    if ar_name and fold_text(ar_name) != fold_text(company.company_name):
        leads_to_match.append(
            ScorerLeadInput(
                company_id=company.company_key,
                company_name=ar_name,
                country=company.country,
                city=company.city,
                domain=company.domain,
                website=company.website,
                description=ar_name,
            )
        )

    raw_cands: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    all_ok = True

    for query in queries:
        if turn is not None:
            await turn("search")
        try:
            if search_fetcher is not None:
                results = await asyncio.to_thread(search_fetcher, query)
            else:
                results = await asyncio.to_thread(_default_searxng_fetch, target_url, query)
        except Exception as exc:
            logger.warning("SearXNG fallback query failed for %s (%s): %s", company.company_key, query[:80], exc)
            all_ok = False
            break
        for lead in leads_to_match:
            collect_candidates(lead, results, seen_urls, raw_cands)

    out = [
        RawCandidate(
            company=company,
            url=item["url"],
            title=item["title"],
            text=item["text"],
            source=extract_domain(item["url"]) or "searxng",
            source_kind="searxng",
            published_date=item.get("published_date") or None,
        )
        for item in raw_cands
    ]
    return out, all_ok
