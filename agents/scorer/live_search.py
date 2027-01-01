"""Phase 3: Polite live timing-signal search via self-hosted SearXNG with strict identity & LLM verification."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

from dotenv import load_dotenv

from agents.scorer.evidence import (
    extract_domain,
    fold_text,
    is_valid_http_url,
    normalize_country_code,
    parse_date,
    scrub_pii_text,
)
from agents.scorer.prompts import SIGNAL_VERIFY_PROMPT
from agents.scorer.schemas import EvidenceRecord, ScorerLeadInput
from agents.scorer.signals import contains_whole_phrase
from shared import llm, search_health
from shared.service import Later

load_dotenv()
logger = logging.getLogger("jusoor.scorer.live_search")

SearchFetcher = Callable[[str], list[dict[str, Any]]]

ALLOWED_LIVE_SIGNAL_TYPES: frozenset[str] = frozenset({
    "expansion", "new_product", "hiring", "tender", "trade_show",
    "regulation", "funding", "ads", "listed_company", "negative",
})
MAX_SIGNAL_AGE_MONTHS = 24.0
ALLOWED_ROLES: frozenset[str] = frozenset({"buyer", "winner", "employer", "issuer"})
QUOTE_MIN_CHARS = 8
DEFAULT_SIGNAL_CHECK_MODEL = "google/gemini-2.5-flash-lite"
DEFAULT_SIGNAL_CHECK_FALLBACK_MODEL = "openai/gpt-4.1-mini"
DEFAULT_SIGNAL_CHECK_MIN_CONFIDENCE = 0.70


def resolve_signal_check_models(
    model: str | None = None,
    fallback_model: str | None = None,
) -> tuple[str, str | None]:
    """Return pinned (primary_model, fallback_model) for SIGNAL_CHECK."""
    primary = (
        (model if model is not None else os.environ.get("SIGNAL_CHECK_MODEL"))
        or DEFAULT_SIGNAL_CHECK_MODEL
    ).strip() or DEFAULT_SIGNAL_CHECK_MODEL
    raw_fallback = (
        fallback_model
        if fallback_model is not None
        else (os.environ["SIGNAL_CHECK_FALLBACK_MODEL"] if "SIGNAL_CHECK_FALLBACK_MODEL" in os.environ
              else DEFAULT_SIGNAL_CHECK_FALLBACK_MODEL)
    )
    fallback = str(raw_fallback or "").strip() or None
    if fallback == primary:
        fallback = None
    return primary, fallback


def signal_check_min_confidence() -> float:
    """Read minimum confidence threshold for SIGNAL_CHECK (clamped to [0.0, 1.0])."""
    raw = os.environ.get("SIGNAL_CHECK_MIN_CONFIDENCE", "")
    if not raw.strip():
        return DEFAULT_SIGNAL_CHECK_MIN_CONFIDENCE
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_SIGNAL_CHECK_MIN_CONFIDENCE
    if not math.isfinite(value):
        return DEFAULT_SIGNAL_CHECK_MIN_CONFIDENCE
    return max(0.0, min(1.0, value))

_COUNTRY_ALIASES: dict[str, tuple[str, ...]] = {
    "EG": ("eg", "egypt", "مصر", "cairo", "القاهرة", "القاهره", "alexandria", "الاسكندرية", "الاسكندريه", "6th of october", "اكتوبر", "giza", "الجيزه"),
    "SA": ("sa", "saudi", "saudi arabia", "ksa", "السعودية", "السعوديه", "riyadh", "الرياض", "jeddah", "جدة", "جده", "dammam", "الدمام"),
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

_GEO_TOKENS: frozenset[str] = frozenset(
    tok
    for aliases in _FOLDED_COUNTRY_ALIASES.values()
    for alias in aliases
    for tok in alias.split()
    if tok
)

_GENERIC_NAME_WORDS: frozenset[str] = frozenset(
    fold_text(w)
    for w in (
        "company", "co", "corp", "corporation", "group", "holding", "holdings",
        "trading", "trade", "factory", "factories", "industrial", "industries",
        "industry", "international", "global", "general", "enterprise", "enterprises",
        "limited", "ltd", "llc", "inc", "sae", "jsc", "wll", "est", "establishment",
        "brothers", "bros", "sons", "services", "service", "solutions", "systems",
        "contracting", "engineering", "egyptian", "arab", "middle", "east", "gulf",
        "national", "modern", "united", "al", "el", "for", "and", "the", "of",
        "شركة", "شركه", "مصنع", "مصانع", "مجموعة", "مجموعه", "تجارة", "للتجارة",
        "التجارة", "التجارية", "صناعة", "للصناعة", "الصناعية", "صناعات",
        "مقاولات", "للمقاولات", "القابضة", "الدولية", "العالمية", "العامة",
        "المصرية", "العربية", "الوطنية", "الحديثة", "المتحدة", "خدمات", "للخدمات",
        "استيراد", "تصدير", "للاستيراد", "والتصدير", "مؤسسة", "المحدودة", "المساهمة",
    )
) | _GEO_TOKENS

_SOCIAL_SKIP_HOSTS = frozenset({
    "facebook.com", "instagram.com", "twitter.com", "x.com", "tiktok.com", "pinterest.com",
    "youtube.com", "reddit.com", "quora.com", "wikipedia.org",
})

# Company-descriptor words (engineer, capacity, investment, procurement, job, eda) are intentionally excluded.
_TIMING_KEYWORDS = (
    "new factory", "new line", "new lines", "production line", "new plant", "new branch", "new facility",
    "expansion", "expand", "expanding", "expanded", "expands",
    "hiring", "vacancy", "vacancies", "recruiting", "recruitment", "now hiring",
    "tender", "tenders", "rfq", "rfp", "bid", "bids", "bidding",
    "launch", "launches", "launched", "launching", "new product", "new products", "new range",
    "exhibitor", "exhibitors", "exhibition", "exhibiting", "trade show", "trade fair", "gulfood", "expo",
    "funding", "funding round", "raised", "series a", "series b", "seed round",
    "sfda", "regulation", "regulations", "labelling", "labeling",
    "مصنع جديد", "خط انتاج", "توسع", "التوسع", "توسعات",
    "توظيف", "التوظيف", "وظائف", "مطلوب",
    "مناقصه", "مناقصات", "طرح",
    "اطلاق", "منتج جديد",
    "معرض", "المعرض", "معارض",
    "تمويل", "جوله تمويل", "تسجيل", "ترخيص",
)
_FOLDED_TIMING_KEYWORDS: tuple[str, ...] = tuple(fold_text(kw) for kw in _TIMING_KEYWORDS if fold_text(kw))

_TOKEN_SPLIT_RE = re.compile(r"[^\w]+", re.UNICODE)


def _name_tokens(text: str | None) -> list[str]:
    folded = fold_text(text)
    if not folded:
        return []
    return [t for t in _TOKEN_SPLIT_RE.split(folded) if t]


def _default_searxng_fetch(base_url: str, query: str, timeout: float = 12.0) -> list[dict[str, Any]]:
    trouble = search_health.problem(base_url)
    if trouble:
        raise RuntimeError("web search not used: " + trouble)
    url = base_url.rstrip("/") + "/search?" + urllib.parse.urlencode({"q": query, "format": "json"})
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "JusoorNeedScorer/0.1", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    return list(payload.get("results") or [])


def queries_for_lead(lead: ScorerLeadInput, max_queries: int = 2) -> list[str]:
    """Two focused queries per company by default (English + Arabic)."""
    name = lead.company_name.strip()
    if not name or max_queries <= 0:
        return []
    country = lead.country.strip()
    queries = [
        f'"{name}" (expansion OR "new factory" OR "new line" OR tender OR RFQ OR hiring OR launch OR exhibition) {country}'.strip(),
        f'"{name}" (توسع OR "مصنع جديد" OR "خط إنتاج" OR مناقصة OR توظيف OR معرض OR إطلاق) {country}'.strip(),
    ]
    return queries[:max_queries]


def matches_company(lead: ScorerLeadInput, result: dict[str, Any]) -> bool:
    """Strict identity check: official domain OR (full name / >=2 distinctive non-geo tokens) + location key."""
    url = str(result.get("url") or "")
    domain = extract_domain(url) or ""
    lead_domain = (lead.domain or extract_domain(lead.website) or "").lower()

    if lead_domain and domain and (domain == lead_domain or domain.endswith("." + lead_domain)):
        return True

    blob = fold_text(" ".join([str(result.get("title") or ""), str(result.get("content") or "")]))
    if not blob:
        return False

    name_folded = fold_text(lead.company_name)
    full_name_match = len(name_folded) >= 3 and contains_whole_phrase(blob, name_folded)

    exclude_tokens = set(_GENERIC_NAME_WORDS)
    exclude_tokens.update(_name_tokens(lead.city))
    exclude_tokens.update(_name_tokens(lead.country))
    distinctive = [t for t in dict.fromkeys(_name_tokens(lead.company_name)) if len(t) >= 3 and t not in exclude_tokens]
    token_match = (
        len(distinctive) >= 2
        and sum(1 for t in distinctive if contains_whole_phrase(blob, t)) >= 2
    )

    if not (full_name_match or token_match):
        return False

    city_folded = fold_text(lead.city)
    country_code = normalize_country_code(lead.country)
    aliases = _FOLDED_COUNTRY_ALIASES.get(country_code, ())
    raw_country_folded = fold_text(lead.country)

    if not city_folded and not country_code and not raw_country_folded:
        return True
    if city_folded and contains_whole_phrase(blob, city_folded):
        return True
    if any(contains_whole_phrase(blob, a) for a in aliases):
        return True
    if raw_country_folded and len(raw_country_folded) >= 3 and contains_whole_phrase(blob, raw_country_folded):
        return True
    return False


def collect_candidates(
    lead: ScorerLeadInput,
    results: list[dict[str, Any]],
    seen_urls: set[str],
    candidates: list[dict[str, str]],
) -> None:
    """Filter search results to whole-word event candidates for LLM verification."""
    for item in results:
        url = str(item.get("url") or "").strip()
        if not is_valid_http_url(url) or url in seen_urls:
            continue
        host = extract_domain(url) or ""
        if host in _SOCIAL_SKIP_HOSTS or any(host.endswith("." + h) for h in _SOCIAL_SKIP_HOSTS):
            continue
        if not matches_company(lead, item):
            continue

        title = str(item.get("title") or "").strip()
        snippet = str(item.get("content") or "").strip()
        combined = f"{title} {snippet}".strip()
        folded = fold_text(combined)
        if not any(contains_whole_phrase(folded, kw) for kw in _FOLDED_TIMING_KEYWORDS):
            continue

        seen_urls.add(url)
        candidates.append({
            "url": url,
            "title": title[:300],
            "text": snippet[:600],
            "combined": combined,
            "published_date": str(item.get("publishedDate") or item.get("date") or "").strip(),
        })


async def verify_candidates(
    lead: ScorerLeadInput,
    candidates: list[dict[str, str]],
    *,
    model: str | None = None,
    fallback_model: str | None = None,
    min_confidence: float | None = None,
    reference_date: date | None = None,
    turn: Callable[[str], Any] | None = None,
) -> tuple[list[EvidenceRecord], bool]:
    """Confirm candidate results in ONE pinned LLM call (with single fallback retry); Python enforces every rule."""
    if not candidates:
        return [], True
    if not llm.available():
        logger.info("LLM unavailable; skipping live signal verification (no word-match fallback).")
        return [], False

    primary_model, resolved_fallback = resolve_signal_check_models(model=model, fallback_model=fallback_model)
    threshold = signal_check_min_confidence() if min_confidence is None else max(0.0, min(1.0, float(min_confidence)))
    try:
        batch_size = max(1, int(os.environ.get("SIGNAL_CHECK_BATCH_SIZE") or 8))
    except ValueError:
        batch_size = 8
    ref = reference_date or datetime.now(timezone.utc).date()
    verified: list[EvidenceRecord] = []
    all_ok = True

    for start in range(0, len(candidates), batch_size):
        batch = candidates[start:start + batch_size]
        payload = {
            "company": {
                "name": lead.company_name,
                "country": lead.country,
                "city": lead.city or "",
                "domain": lead.domain or extract_domain(lead.website) or "",
            },
            "results": [
                {
                    "id": idx,
                    "title": cand["title"],
                    "text": cand["text"],
                    "url": cand["url"],
                    "published_date": cand["published_date"] or None,
                }
                for idx, cand in enumerate(batch, start=1)
            ],
        }
        max_tokens = max(900, min(4096, 220 * len(batch) + 200))

        answer: Any = None
        last_error: str | None = None
        for idx_attempt, candidate_model in enumerate((primary_model, resolved_fallback)):
            if not candidate_model:
                continue
            try:
                if turn is not None:
                    await turn("llm:signal_check")
                answer = await llm.ask_json(
                    SIGNAL_VERIFY_PROMPT,
                    payload,
                    model=candidate_model,
                    max_tokens=max_tokens,
                    prompt_name="jusoor/scorer/verify-signals",
                )
            except Later:
                raise
            except Exception as exc:
                last_error = f"{candidate_model}: {exc}"
                answer = None
                if idx_attempt == 0 and resolved_fallback:
                    logger.warning("SIGNAL_CHECK primary model failed (%s); retrying with fallback %s.", exc, resolved_fallback)
                    continue
                break
            if isinstance(answer, dict) and isinstance(answer.get("results"), list):
                break
            last_error = f"{candidate_model}: unusable JSON shape"
            answer = None
            if idx_attempt == 0 and resolved_fallback:
                logger.warning("SIGNAL_CHECK primary model returned unusable JSON shape; retrying with fallback %s.", resolved_fallback)
                continue

        if not isinstance(answer, dict) or not isinstance(answer.get("results"), list):
            logger.warning("Signal verification LLM failed (%s); keeping no signals for this batch.", last_error or "invalid")
            all_ok = False
            continue

        seen_ids: set[int] = set()
        for item in answer["results"]:
            if not isinstance(item, dict):
                continue
            raw_id = item.get("id")
            if isinstance(raw_id, bool) or not isinstance(raw_id, int):
                continue
            if raw_id < 1 or raw_id > len(batch) or raw_id in seen_ids:
                continue
            seen_ids.add(raw_id)

            if item.get("same_company") is not True or item.get("is_event") is not True:
                continue

            raw_conf = item.get("confidence")
            if raw_conf is None or isinstance(raw_conf, bool) or not isinstance(raw_conf, (int, float)):
                continue
            conf_val = float(raw_conf)
            if not math.isfinite(conf_val) or conf_val < threshold or conf_val > 1.0:
                continue

            sig_type = str(item.get("type") or "").strip().lower()
            if sig_type not in ALLOWED_LIVE_SIGNAL_TYPES:
                continue

            role = item.get("role")
            if role is not None and (not isinstance(role, str) or role.strip().lower() not in ALLOWED_ROLES):
                continue

            cand = batch[raw_id - 1]
            quote = str(item.get("quote") or "").strip()
            if not llm.quoted(quote, cand["combined"], min_chars=QUOTE_MIN_CHARS):
                continue

            cand_date = parse_date(cand["published_date"]) if cand["published_date"] else None
            if cand_date is not None and (ref - cand_date).days / 30.4375 > MAX_SIGNAL_AGE_MONTHS:
                continue
            parsed = parse_date(item.get("date")) if item.get("date") else None
            if parsed is None:
                parsed = cand_date
            if parsed is not None:
                if parsed > ref + timedelta(days=1):
                    continue
                if (ref - parsed).days / 30.4375 > MAX_SIGNAL_AGE_MONTHS:
                    continue

            clean_quote = scrub_pii_text(quote)
            if not clean_quote:
                continue
            if len(clean_quote) > 300:
                trimmed = clean_quote[:300].rsplit(None, 1)[0]
                clean_quote = trimmed if len(trimmed) >= QUOTE_MIN_CHARS else clean_quote[:300]
            verified.append(
                EvidenceRecord(
                    evidence_id=f"ev_live_{len(verified) + 1}",
                    signal_type=sig_type,  # type: ignore[arg-type]
                    claim=clean_quote,
                    source_url=cand["url"],
                    snippet=clean_quote,
                    observed_date=parsed.isoformat() if parsed else None,
                    source_name="live_search",
                    trust_weight=0.85,
                )
            )

    return verified, all_ok


async def search_company_signals(
    lead: ScorerLeadInput,
    *,
    base_url: str | None = None,
    fetcher: SearchFetcher | None = None,
    turn: Callable[[str], Any] | None = None,
    max_queries: int = 2,
    reference_date: date | None = None,
    verify_model: str | None = None,
) -> tuple[list[EvidenceRecord], bool]:
    """Stateless per-job signal search + LLM verification. Safe to run concurrently across service slots."""
    queries = queries_for_lead(lead, max_queries=max_queries)
    if not queries:
        return [], True

    target_url = base_url or os.getenv("JUSOOR_SEARXNG_URL", "http://127.0.0.1:8888")

    def _fetch(query: str) -> list[dict[str, Any]]:
        if fetcher is not None:
            return fetcher(query)
        return _default_searxng_fetch(target_url, query)

    candidates: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    any_query_ok = False

    for query in queries:
        if turn is not None:
            try:
                await turn("search")
            except Exception as exc:
                logger.info("Deferred live signal search (%s).", exc)
                return [], False
        try:
            results = await asyncio.to_thread(_fetch, query)
            any_query_ok = True
        except Exception as exc:
            logger.warning("SearXNG search unavailable (%s); skipping live signals.", exc)
            break
        collect_candidates(lead, results, seen_urls, candidates)

    if not any_query_ok:
        return [], False

    return await verify_candidates(
        lead,
        candidates,
        model=verify_model,
        reference_date=reference_date,
        turn=turn,
    )


class LiveSignalSearcher:
    """CLI / batch helper that caches queries and verifies candidates via the LLM (no word-match fallback)."""

    def __init__(
        self,
        base_url: str | None = None,
        *,
        fetcher: SearchFetcher | None = None,
        min_interval_seconds: float = 1.5,
        max_queries_per_lead: int = 2,
        budget_seconds: float = 60.0,
        reference_date: date | None = None,
        verify_model: str | None = None,
    ):
        self.base_url = base_url or os.getenv("JUSOOR_SEARXNG_URL", "http://127.0.0.1:8888")
        self._fetcher = fetcher
        self.min_interval_seconds = min_interval_seconds
        self.max_queries_per_lead = max_queries_per_lead
        self.budget_seconds = budget_seconds
        self.reference_date = reference_date
        self.verify_model = verify_model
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
        return queries_for_lead(lead, max_queries=self.max_queries_per_lead)

    def _matches_company(self, lead: ScorerLeadInput, result: dict[str, Any]) -> bool:
        return matches_company(lead, result)

    def _fetch_one(self, query: str) -> list[dict[str, Any]]:
        if self._fetcher is not None:
            return self._fetcher(query)
        return _default_searxng_fetch(self.base_url, query)

    def search_lead(self, lead: ScorerLeadInput) -> list[EvidenceRecord]:
        """Synchronous timing-signal search for one lead (never raises)."""
        if self._unavailable:
            return []
        try:
            asyncio.get_running_loop()
            logger.warning("search_lead() called inside an active event loop; use search_lead_async().")
            return []
        except RuntimeError:
            return asyncio.run(self.search_lead_async(lead))

    async def search_lead_async(self, lead: ScorerLeadInput) -> list[EvidenceRecord]:
        """Non-blocking async timing-signal search with shared pacing lock and LLM confirmation."""
        if self._unavailable:
            return []
        if self._run_started_at is None:
            self._run_started_at = time.monotonic()
        if self._async_lock is None:
            self._async_lock = asyncio.Lock()

        candidates: list[dict[str, str]] = []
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

            collect_candidates(lead, results, seen_urls, candidates)

        if not candidates:
            return []
        verified, _ = await verify_candidates(
            lead,
            candidates,
            model=self.verify_model,
            reference_date=self.reference_date,
        )
        return verified
