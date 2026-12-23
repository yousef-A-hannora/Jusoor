"""Phase 3: Polite live timing-signal search via self-hosted SearXNG (stdlib, sync + non-blocking async)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import urllib.parse
import urllib.request
from typing import Any, Callable

from dotenv import load_dotenv

from agents.scorer.evidence import (
    extract_domain,
    fold_text,
    is_valid_http_url,
    normalize_country_code,
    parse_date,
)
from agents.scorer.schemas import EvidenceRecord, ScorerLeadInput
from agents.scorer.signals import map_signal_type

load_dotenv()
logger = logging.getLogger("jusoor.scorer.live_search")

SearchFetcher = Callable[[str], list[dict[str, Any]]]

_COUNTRY_ALIASES: dict[str, tuple[str, ...]] = {
    "EG": ("eg", "egypt", "مصر", "cairo", "القاهرة", "القاهره", "alexandria", "الاسكندرية", "الاسكندريه", "6th of october", "اكتوبر", "giza", "الجيزه"),
    "SA": ("sa", "saudi", "ksa", "السعودية", "السعوديه", "riyadh", "الرياض", "jeddah", "جدة", "جده", "dammam", "الدمام"),
    "AE": ("ae", "uae", "emirates", "الامارات", "dubai", "دبي", "abu dhabi", "ابوظبي", "sharjah", "الشارقة", "الشارقه"),
    "KW": ("kw", "kuwait", "الكويت", "salmiya", "السالميه", "shuwaikh", "الشويخ"),
    "BH": ("bh", "bahrain", "البحرين", "manama", "المنامه"),
    "QA": ("qa", "qatar", "قطر", "doha", "الدوحه"),
    "OM": ("om", "oman", "عمان", "muscat", "مسقط"),
    "JO": ("jo", "jordan", "الاردن", "amman", "عمان"),
}
_FOLDED_COUNTRY_ALIASES: dict[str, tuple[str, ...]] = {
    cc: tuple(fold_text(a) for a in aliases if fold_text(a))
    for cc, aliases in _COUNTRY_ALIASES.items()
}

_SOCIAL_SKIP_HOSTS = frozenset({
    "facebook.com", "instagram.com", "twitter.com", "x.com", "tiktok.com", "pinterest.com",
    "youtube.com", "reddit.com", "quora.com", "wikipedia.org",
})

_TIMING_KEYWORDS = (
    "new factory", "new line", "production line", "expansion", "expand", "capacity",
    "hiring", "vacancy", "job", "engineer", "procurement", "tender", "rfq", "bid",
    "launch", "new product", "exhibitor", "exhibition", "trade show", "gulfood",
    "funding", "investment", "raised", "sfda", "eda",
    "مصنع جديد", "خط انتاج", "توسع", "توظيف", "وظائف", "مناقصه", "مناقصات", "اطلاق", "معرض", "تمويل",
)
_FOLDED_TIMING_KEYWORDS: tuple[str, ...] = tuple(fold_text(kw) for kw in _TIMING_KEYWORDS)


def _default_searxng_fetch(base_url: str, query: str, timeout: float = 12.0) -> list[dict[str, Any]]:
    url = base_url.rstrip("/") + "/search?" + urllib.parse.urlencode({"q": query, "format": "json"})
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "JusoorNeedScorer/0.1", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    return list(payload.get("results") or [])


class LiveSignalSearcher:
    """Searches SearXNG politely for fresh timing signals with two-key identity verification."""

    def __init__(
        self,
        base_url: str | None = None,
        *,
        fetcher: SearchFetcher | None = None,
        min_interval_seconds: float = 1.5,
        max_queries_per_lead: int = 3,
        budget_seconds: float = 60.0,
    ):
        self.base_url = base_url or os.getenv("JUSOOR_SEARXNG_URL", "http://127.0.0.1:8888")
        self._fetcher = fetcher
        self.min_interval_seconds = min_interval_seconds
        self.max_queries_per_lead = max_queries_per_lead
        self.budget_seconds = budget_seconds
        self._cache: dict[str, list[dict[str, Any]]] = {}
        self._last_query_at: float = 0.0
        self._run_started_at: float | None = None
        self._unavailable = False
        self._async_lock: asyncio.Lock | None = None
        self.queries_sent: int = 0
        self.cache_hits: int = 0

    def reset_budget(self) -> None:
        self._run_started_at = time.monotonic()
        self._unavailable = False
        self.queries_sent = 0
        self.cache_hits = 0

    def _queries_for(self, lead: ScorerLeadInput) -> list[str]:
        name = lead.company_name.strip()
        if not name:
            return []
        country = lead.country.strip()
        queries = [
            f'"{name}" (expansion OR "new line" OR "new factory" OR launch) {country}'.strip(),
            f'"{name}" (tender OR RFQ OR hiring OR exhibition OR Gulfood) {country}'.strip(),
            f'"{name}" (توسع OR "مصنع جديد" OR مناقصة OR توظيف OR معرض)'.strip(),
        ]
        return queries[: self.max_queries_per_lead]

    def _matches_company(self, lead: ScorerLeadInput, result: dict[str, Any]) -> bool:
        """Two-key identity rule: (name OR official domain) AND (country OR city OR domain)."""
        url = str(result.get("url") or "")
        domain = extract_domain(url) or ""
        blob = fold_text(" ".join([str(result.get("title") or ""), str(result.get("content") or "")]))
        name_folded = fold_text(lead.company_name)
        lead_domain = (lead.domain or extract_domain(lead.website) or "").lower()

        domain_match = bool(lead_domain and domain and (domain == lead_domain or domain.endswith("." + lead_domain)))
        name_match = False
        if name_folded:
            if name_folded in blob:
                name_match = True
            else:
                tokens = [t for t in name_folded.split() if len(t) >= 4]
                if tokens and sum(1 for t in tokens if t in blob) >= min(2, len(tokens)):
                    name_match = True

        if not (domain_match or name_match):
            return False

        # Second confirming key
        if domain_match:
            return True
        city_folded = fold_text(lead.city)
        if city_folded and city_folded in blob:
            return True
        country_code = normalize_country_code(lead.country)
        aliases = _FOLDED_COUNTRY_ALIASES.get(country_code, ())
        if any(a in blob for a in aliases):
            return True
        raw_country_folded = fold_text(lead.country)
        if raw_country_folded and len(raw_country_folded) >= 3 and raw_country_folded in blob:
            return True
        return False

    def _extract_signals_from_results(
        self,
        lead: ScorerLeadInput,
        results: list[dict[str, Any]],
        seen_urls: set[str],
        found: list[EvidenceRecord],
    ) -> None:
        for item in results:
            url = str(item.get("url") or "").strip()
            if not is_valid_http_url(url) or url in seen_urls:
                continue
            host = extract_domain(url) or ""
            if host in _SOCIAL_SKIP_HOSTS or any(host.endswith("." + h) for h in _SOCIAL_SKIP_HOSTS):
                continue
            if not self._matches_company(lead, item):
                continue

            title = str(item.get("title") or "").strip()
            snippet = str(item.get("content") or "").strip()
            combined = f"{title} {snippet}"
            folded = fold_text(combined)
            if not any(kw in folded for kw in _FOLDED_TIMING_KEYWORDS):
                continue

            sig_type = map_signal_type("", combined)
            if sig_type == "news":
                continue
            parsed = parse_date(item.get("publishedDate") or item.get("date") or combined)
            seen_urls.add(url)
            found.append(
                EvidenceRecord(
                    evidence_id=f"ev_live_{len(found) + 1}",
                    signal_type=sig_type,
                    claim=(title or snippet)[:300],
                    source_url=url,
                    snippet=snippet[:300],
                    observed_date=parsed.isoformat() if parsed else None,
                    source_name="live_searxng",
                    trust_weight=0.8,
                )
            )

    def _fetch_one(self, query: str) -> list[dict[str, Any]]:
        if self._fetcher is not None:
            return self._fetcher(query)
        return _default_searxng_fetch(self.base_url, query)

    def search_lead(self, lead: ScorerLeadInput) -> list[EvidenceRecord]:
        """Synchronous timing-signal search for one lead (never raises)."""
        if self._unavailable:
            return []
        if self._run_started_at is None:
            self._run_started_at = time.monotonic()

        found: list[EvidenceRecord] = []
        seen_urls: set[str] = set()

        for query in self._queries_for(lead):
            if time.monotonic() - self._run_started_at >= self.budget_seconds:
                logger.info("LiveSignalSearcher time budget reached (%.1fs).", self.budget_seconds)
                break

            if query in self._cache:
                self.cache_hits += 1
                results = self._cache[query]
            else:
                elapsed = time.monotonic() - self._last_query_at
                if self._last_query_at > 0 and elapsed < self.min_interval_seconds:
                    time.sleep(self.min_interval_seconds - elapsed)
                self._last_query_at = time.monotonic()
                self.queries_sent += 1
                try:
                    results = self._fetch_one(query)
                except Exception as exc:
                    logger.warning("SearXNG search unavailable (%s); skipping remaining live queries.", exc)
                    self._unavailable = True
                    break
                self._cache[query] = results

            self._extract_signals_from_results(lead, results, seen_urls, found)

        return found

    async def search_lead_async(self, lead: ScorerLeadInput) -> list[EvidenceRecord]:
        """Non-blocking async timing-signal search with shared pacing lock (never freezes event loop)."""
        if self._unavailable:
            return []
        if self._run_started_at is None:
            self._run_started_at = time.monotonic()
        if self._async_lock is None:
            self._async_lock = asyncio.Lock()

        found: list[EvidenceRecord] = []
        seen_urls: set[str] = set()

        for query in self._queries_for(lead):
            if time.monotonic() - self._run_started_at >= self.budget_seconds:
                logger.info("LiveSignalSearcher time budget reached (%.1fs).", self.budget_seconds)
                break

            if query in self._cache:
                self.cache_hits += 1
                results = self._cache[query]
            else:
                async with self._async_lock:
                    if self._unavailable:
                        break
                    if query in self._cache:
                        self.cache_hits += 1
                        results = self._cache[query]
                    else:
                        if time.monotonic() - self._run_started_at >= self.budget_seconds:
                            break
                        elapsed = time.monotonic() - self._last_query_at
                        if self._last_query_at > 0 and elapsed < self.min_interval_seconds:
                            await asyncio.sleep(self.min_interval_seconds - elapsed)
                        self._last_query_at = time.monotonic()
                        self.queries_sent += 1
                        try:
                            results = await asyncio.to_thread(self._fetch_one, query)
                        except Exception as exc:
                            logger.warning("SearXNG search unavailable (%s); skipping remaining live queries.", exc)
                            self._unavailable = True
                            break
                        self._cache[query] = results

            self._extract_signals_from_results(lead, results, seen_urls, found)

        return found
