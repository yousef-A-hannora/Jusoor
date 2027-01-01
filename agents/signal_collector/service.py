"""Service `signal-collector`: 24/7 Track A feeds + Track B company buying-signal collector.

    python -m agents.signal_collector.service

Starts with SIGNALS_TRIAL (default 200) companies before human review sets JUSOOR_SIGNALS_APPROVED=1.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import date
from pathlib import Path
from typing import Any

from agents.scorer.evidence import extract_domain, has_arabic
from agents.signal_collector import planner
from agents.signal_collector.connectors.company_site import (
    probe_company_site,
    search_searxng_fallback,
)
from agents.signal_collector.connectors.exhibitions import (
    ExhibitorEntry,
    match_exhibitors,
    parse_exhibitors_page,
)
from agents.signal_collector.connectors.jobs import (
    JobPosting,
    aggregate_job_bursts,
    parse_jobs_feed,
)
from agents.signal_collector.connectors.regulation import (
    RegulationNotice,
    match_regulation_notices,
    parse_regulation_feed,
)
from agents.signal_collector.connectors.rss_news import (
    FeedItem,
    match_feed_items,
    parse_feed_xml,
    parse_sitemap_index,
)
from agents.signal_collector.connectors.tenders import (
    TenderItem,
    match_tenders,
    parse_tenders_feed,
)
from agents.signal_collector.http import PoliteFetcher
from agents.signal_collector.matcher import CompanyTarget, EntityMatcher
from agents.signal_collector.verifier import (
    RawCandidate,
    SignalVerifier,
    canonicalize_url,
    save_verified_signals,
)
from shared import llm, tickets
from shared.service import Later, Service, start
from shared.tracing import company_trace_session

logger = logging.getLogger("jusoor.signal_collector")
_HIGH_INTENT_TYPES = frozenset({
    "expansion", "new_product", "hiring", "tender", "trade_show", "regulation", "funding",
})
DEFAULT_MATCHER_TTL = 600.0
MAX_CHILD_SITEMAPS = 3


def load_company(conn, company_id: int) -> CompanyTarget | None:
    # Note: core.companies has no separate company_name_ar column; detect Arabic script in company_name.
    row = conn.execute(
        """SELECT company_id, company_key, company_name, country, city, domain, website
           FROM core.companies WHERE company_id = %s""",
        (company_id,),
    ).fetchone()
    if row is None:
        return None
    name = row["company_name"]
    return CompanyTarget(
        company_id=row["company_id"],
        company_key=row["company_key"],
        company_name=name,
        country=row["country"] or "",
        city=row["city"],
        domain=row["domain"],
        website=row["website"],
        company_name_ar=name if has_arabic(name) else None,
    )


def load_feed_state(conn, feed_name: str) -> dict | None:
    return conn.execute(
        "SELECT * FROM analytics.signal_feed_state WHERE feed_name = %s",
        (feed_name,),
    ).fetchone()


def update_feed_state(
    conn,
    feed_name: str,
    *,
    ok: bool,
    etag: str | None = None,
    last_modified: str | None = None,
    error: str | None = None,
    pause: bool = False,
) -> None:
    if ok:
        conn.execute(
            """UPDATE analytics.signal_feed_state
               SET last_run_at = now(), last_ok_at = now(), consecutive_failures = 0,
                   last_error = NULL,
                   etag = coalesce(%s, etag),
                   last_modified = coalesce(%s, last_modified)
               WHERE feed_name = %s""",
            (etag, last_modified, feed_name),
        )
    elif pause:
        conn.execute(
            """UPDATE analytics.signal_feed_state
               SET last_run_at = now(),
                   consecutive_failures = greatest(consecutive_failures + 1, %s),
                   last_error = %s
               WHERE feed_name = %s""",
            (planner.MAX_FEED_FAILURES, str(error or "paused")[:400], feed_name),
        )
    else:
        conn.execute(
            """UPDATE analytics.signal_feed_state
               SET last_run_at = now(),
                   consecutive_failures = consecutive_failures + 1,
                   last_error = %s
               WHERE feed_name = %s""",
            (str(error or "fetch_error")[:400], feed_name),
        )


def load_existing_signal_keys(conn, company_keys: list[str]) -> set[tuple[str, str]]:
    """Return existing (company_key, canonical_evidence_url) pairs from analytics.fact_signal."""
    if not company_keys:
        return set()
    rows = conn.execute(
        """SELECT company_key, evidence_url
           FROM analytics.fact_signal
           WHERE company_key = ANY(%s)""",
        (company_keys,),
    ).fetchall()
    out: set[tuple[str, str]] = set()
    for r in rows:
        canon = canonicalize_url(r["evidence_url"]) or str(r["evidence_url"] or "").strip()
        if r["company_key"] and canon:
            out.add((r["company_key"], canon))
    return out


def is_site_blocked(conn, domain: str) -> bool:
    """True when `domain` is listed in meta.blocked_sites and has not been explicitly allowed."""
    dom = extract_domain(domain) or str(domain or "").strip().lower().removeprefix("www.")
    if not dom:
        return False
    row = conn.execute(
        "SELECT 1 FROM meta.blocked_sites WHERE domain = %s AND review_status <> 'allowed'",
        (dom,),
    ).fetchone()
    return row is not None


def record_blocked_site(
    conn,
    domain: str,
    url: str,
    status: int,
    reason: str,
    *,
    origin: str = "signal_collector",
) -> None:
    """Record a 401/403/429/503/CAPTCHA block in meta.blocked_sites (matching collector frontier.block_site)."""
    dom = extract_domain(domain) or extract_domain(url) or str(domain or "").strip().lower().removeprefix("www.")
    if not dom:
        return
    http_status = int(status) if status else None
    block_kind = {
        401: "login_required",
        403: "forbidden",
        429: "rate_limited",
        503: "unavailable_or_challenge",
    }.get(http_status, "captcha_challenge")
    site = conn.execute(
        "SELECT site_id, kind, country, category, origin FROM crawl.sites WHERE domain = %s",
        (dom,),
    ).fetchone()
    cand = conn.execute(
        "SELECT first_url FROM discovery.candidates WHERE domain = %s",
        (dom,),
    ).fetchone()
    site_id = site["site_id"] if site else None
    site_kind = site["kind"] if site else "unknown"
    country = site["country"] if site else None
    category = site["category"] if site else None
    site_origin = (site["origin"] if site and site.get("origin") else None) or origin
    found_url = cand["first_url"] if cand else None
    conn.execute(
        """INSERT INTO meta.blocked_sites
               (domain, site_id, website, block_kind, http_status, blocked_url,
                found_url, origin, site_kind, country, category, reason)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT (domain) DO UPDATE SET
               block_kind = EXCLUDED.block_kind,
               http_status = COALESCE(EXCLUDED.http_status, meta.blocked_sites.http_status),
               blocked_url = COALESCE(EXCLUDED.blocked_url, meta.blocked_sites.blocked_url),
               reason = EXCLUDED.reason,
               last_blocked_at = now(),
               times_blocked = meta.blocked_sites.times_blocked + 1""",
        (
            dom,
            site_id,
            f"https://{dom}",
            block_kind,
            http_status,
            url or None,
            found_url,
            site_origin,
            site_kind,
            country,
            category,
            str(reason or "bot_blocked")[:500],
        ),
    )


def give_up_company(conn, job, error) -> None:
    """Stop permanently crashing company jobs from spinning in top_up by recording a 0-found cooldown check."""
    try:
        company = load_company(conn, int(job["key"]))
    except (TypeError, ValueError):
        return
    if company is None:
        return
    logger.warning("Giving up on signal_company %s (%s): %s", company.company_key, job["key"], error)
    conn.execute(
        """INSERT INTO analytics.signal_checks (company_key, found, checked_at)
           VALUES (%s, 0, now())
           ON CONFLICT (company_key) DO UPDATE SET found = 0, checked_at = now()""",
        (company.company_key,),
    )


def give_up_feed(conn, job, error) -> None:
    """Increment feed failure count when a signal_feed job exhausts retries."""
    feed_name = str(job["key"])
    logger.warning("Giving up on signal_feed %s: %s", feed_name, error)
    update_feed_state(conn, feed_name, ok=False, error=f"job_failed: {error}")


class SignalCollector:
    def __init__(
        self,
        *,
        fetcher: PoliteFetcher | None = None,
        verifier: SignalVerifier | None = None,
        search_fetcher=None,
        feeds_path=None,
        reference_date: date | None = None,
        matcher_ttl: float = DEFAULT_MATCHER_TTL,
    ):
        self._service: Any = None
        if fetcher is None:
            self.fetcher = PoliteFetcher(
                is_blocked_cb=self._is_blocked,
                on_blocked_cb=self._on_blocked,
            )
        else:
            self.fetcher = fetcher
            if self.fetcher._is_blocked_cb is None:
                self.fetcher._is_blocked_cb = self._is_blocked
            if self.fetcher._on_blocked_cb is None:
                self.fetcher._on_blocked_cb = self._on_blocked

        self.verifier = verifier or SignalVerifier(reference_date=reference_date)
        self.search_fetcher = search_fetcher
        self.feeds_path = feeds_path
        self.reference_date = reference_date
        self.matcher_ttl = max(0.0, float(matcher_ttl))
        self._matcher_cache: tuple[float, EntityMatcher] | None = None
        self._matcher_lock = asyncio.Lock()
        self._feeds_cache: tuple[int, dict[str, dict[str, Any]]] | None = None

    def bind_service(self, service: Any) -> None:
        self._service = service

    async def _is_blocked(self, domain: str) -> bool:
        if self._service is None:
            return False
        return bool(await self._service.db(is_site_blocked, domain))

    async def _on_blocked(self, domain: str, url: str, status: int, reason: str) -> None:
        logger.info("Respecting block on %s (%s): %s", domain, status, reason)
        if self._service is not None:
            await self._service.db(record_blocked_site, domain, url, status, reason)

    async def _get_matcher(self, service) -> EntityMatcher:
        now = time.monotonic()
        if self._matcher_cache is not None and now < self._matcher_cache[0]:
            return self._matcher_cache[1]
        async with self._matcher_lock:
            now = time.monotonic()
            if self._matcher_cache is not None and now < self._matcher_cache[0]:
                return self._matcher_cache[1]
            matcher = await service.db(EntityMatcher.from_postgres)
            self._matcher_cache = (time.monotonic() + self.matcher_ttl, matcher)
            return matcher

    def _feed_meta(self, feed_name: str) -> dict[str, Any]:
        target = Path(self.feeds_path or planner.DEFAULT_FEEDS_PATH)
        try:
            mtime = target.stat().st_mtime_ns
        except OSError:
            return {}
        if self._feeds_cache is None or self._feeds_cache[0] != mtime:
            by_name = {str(f["name"]): f for f in planner.load_feeds(target)}
            self._feeds_cache = (mtime, by_name)
        return dict(self._feeds_cache[1].get(feed_name) or {})

    def _dispatch_feed(
        self,
        kind: str,
        xml_texts: str | list[str],
        meta: dict[str, Any],
        matcher: EntityMatcher,
        feed_url: str | None = None,
    ) -> list[RawCandidate]:
        source = str(meta.get("name") or kind)
        country_hint = meta.get("country") if meta.get("country") not in (None, "", "MENA") else None
        default_type = meta.get("default_signal_type")
        effective_feed_url = feed_url or str(meta.get("url") or "") or None
        payloads = [xml_texts] if isinstance(xml_texts, str) else list(xml_texts)
        norm_kind = str(kind or "rss_news").strip().lower()

        if norm_kind == "jobs":
            postings: list[JobPosting] = []
            seen_j: set[tuple[str, str]] = set()
            for payload in payloads:
                for post in parse_jobs_feed(payload, effective_feed_url or source):
                    jk = (post.url, post.title.lower())
                    if jk not in seen_j:
                        seen_j.add(jk)
                        postings.append(post)
            return aggregate_job_bursts(
                postings,
                matcher,
                source=source,
                country_hint=country_hint,
                feed_url=effective_feed_url,
                reference_date=self.reference_date,
            )

        if norm_kind == "tenders":
            tenders: list[TenderItem] = []
            seen_t: set[str] = set()
            for payload in payloads:
                for tender in parse_tenders_feed(
                    payload, effective_feed_url or source, reference_date=self.reference_date
                ):
                    if tender.url not in seen_t:
                        seen_t.add(tender.url)
                        tenders.append(tender)
            return match_tenders(
                tenders,
                matcher,
                source=source,
                country_hint=country_hint,
                feed_url=effective_feed_url,
                reference_date=self.reference_date,
            )

        if norm_kind == "exhibitions":
            event_name = str(meta.get("event_name") or source)
            event_date = str(meta.get("event_date") or "").strip() or None
            entries: list[ExhibitorEntry] = []
            seen_e: set[str] = set()
            for payload in payloads:
                for entry in parse_exhibitors_page(
                    payload,
                    effective_feed_url or source,
                    event_name=event_name,
                    event_date=event_date,
                ):
                    ek = entry.name.lower()
                    if ek not in seen_e:
                        seen_e.add(ek)
                        entries.append(entry)
            return match_exhibitors(
                entries,
                matcher,
                source=source,
                event_name=event_name,
                country_hint=country_hint,
                feed_url=effective_feed_url,
                reference_date=self.reference_date,
            )

        if norm_kind == "regulation":
            regulator_name = str(meta.get("regulator_name") or source)
            notices: list[RegulationNotice] = []
            seen_r: set[str] = set()
            for payload in payloads:
                for notice in parse_regulation_feed(payload, effective_feed_url or source):
                    if notice.url not in seen_r:
                        seen_r.add(notice.url)
                        notices.append(notice)
            return match_regulation_notices(
                notices,
                matcher,
                source=source,
                regulator_name=regulator_name,
                country_hint=country_hint,
                feed_url=effective_feed_url,
            )

        items: list[FeedItem] = []
        seen_item_urls: set[str] = set()
        for payload in payloads:
            for item in parse_feed_xml(payload):
                if item.url not in seen_item_urls:
                    seen_item_urls.add(item.url)
                    items.append(item)
        return match_feed_items(
            items,
            matcher,
            source=source,
            source_kind="feed_news",
            country_hint=country_hint,
            default_signal_type=default_type,
            feed_url=effective_feed_url,
        )

    @staticmethod
    def _limit_for_feed_kind(kind: str | None) -> str:
        norm = str(kind or "rss_news").strip().lower()
        if norm == "jobs":
            return "jobs:fetch"
        if norm == "tenders":
            return "tenders:fetch"
        return "feed:fetch"

    async def handle_feed(self, job, service):
        if service is not None:
            self.bind_service(service)
        feed_name = str(job["key"])
        state = await service.db(load_feed_state, feed_name)
        if state is None or not state["enabled"]:
            return None
        meta = self._feed_meta(feed_name)
        limit_bucket = self._limit_for_feed_kind(state.get("kind"))
        await service.turn(limit_bucket)
        res = await self.fetcher.fetch(
            state["url"],
            etag=state.get("etag"),
            last_modified=state.get("last_modified"),
        )
        if res.outcome == "not_modified":
            return lambda conn: update_feed_state(
                conn, feed_name, ok=True, etag=res.etag, last_modified=res.last_modified
            )
        if res.outcome in ("robots_denied", "bot_blocked"):
            logger.warning(
                "Pausing feed %s after %s (%s); will not retry without manual review.",
                feed_name, res.outcome, res.error,
            )
            return lambda conn: update_feed_state(
                conn,
                feed_name,
                ok=False,
                error=f"paused_{res.outcome}: {res.error}",
                pause=True,
            )
        if res.outcome != "ok":
            return lambda conn: update_feed_state(conn, feed_name, ok=False, error=f"{res.outcome}: {res.error}")

        # Handle <sitemapindex> feeds by politely fetching top child sitemaps (sorted by lastmod DESC).
        child_urls = await asyncio.to_thread(parse_sitemap_index, res.text, MAX_CHILD_SITEMAPS)
        xml_payloads: list[str] = []
        children_ok = True
        if child_urls:
            for child_url in child_urls:
                await service.turn(limit_bucket)
                child_res = await self.fetcher.fetch(child_url)
                if child_res.outcome == "ok" and child_res.text:
                    xml_payloads.append(child_res.text)
                else:
                    children_ok = False
                    if child_res.outcome in ("robots_denied", "bot_blocked"):
                        logger.warning(
                            "Pausing feed %s after child sitemap %s returned %s (%s).",
                            feed_name, child_url, child_res.outcome, child_res.error,
                        )
                        return lambda conn: update_feed_state(
                            conn,
                            feed_name,
                            ok=False,
                            error=f"paused_{child_res.outcome}: {child_res.error}",
                            pause=True,
                        )
            if not xml_payloads:
                return lambda conn: update_feed_state(
                    conn, feed_name, ok=False, error="sitemapindex_children_failed"
                )
        else:
            xml_payloads = [res.text]

        matcher = await self._get_matcher(service)
        candidates = await asyncio.to_thread(
            self._dispatch_feed, state["kind"], xml_payloads, meta, matcher, state["url"]
        )
        by_company: dict[str, tuple[CompanyTarget, list[RawCandidate]]] = {}
        for cand in candidates:
            by_company.setdefault(cand.company.company_key, (cand.company, []))[1].append(cand)

        existing = set(await service.db(load_existing_signal_keys, list(by_company.keys())))
        verified_by_company: dict[str, list] = {}
        all_verified_ok = True
        for key, (company, cands) in by_company.items():
            verified, v_ok = await self.verifier.verify_company_batch(
                company, cands, turn=service.turn, existing_keys=existing
            )
            all_verified_ok = all_verified_ok and v_ok
            if verified:
                verified_by_company[key] = verified
                for sig in verified:
                    canon_sig = canonicalize_url(sig.evidence_url)
                    if canon_sig:
                        existing.add((key, canon_sig))

        feed_complete_ok = all_verified_ok and children_ok
        fail_reason = "verification_failed" if not all_verified_ok else "partial_sitemapindex_failure"

        def save(conn):
            for key, sigs in verified_by_company.items():
                _, hi_inserted = save_verified_signals(conn, key, sigs, record_check=False)
                if hi_inserted > 0:
                    comp_id = by_company[key][0].company_id
                    if comp_id is None:
                        row = conn.execute(
                            "SELECT company_id FROM core.companies WHERE company_key = %s",
                            (key,),
                        ).fetchone()
                        comp_id = row["company_id"] if row else None
                    if comp_id is not None:
                        tickets.refresh_leads_for_company(conn, comp_id)
            if feed_complete_ok:
                update_feed_state(conn, feed_name, ok=True, etag=res.etag, last_modified=res.last_modified)
            else:
                update_feed_state(conn, feed_name, ok=False, error=fail_reason)

        return save

    @company_trace_session
    async def handle_company(self, job, service):
        if service is not None:
            self.bind_service(service)
        company = await service.db(load_company, int(job["key"]))
        if company is None:
            return None
        if not llm.available():
            raise Later("LLM unavailable", seconds=3600)

        cands = await probe_company_site(company, self.fetcher, reference_date=self.reference_date)
        existing = set(await service.db(load_existing_signal_keys, [company.company_key]))
        verified, ok = await self.verifier.verify_company_batch(
            company, cands, turn=service.turn, existing_keys=existing
        )
        if ok:
            for c in cands:
                canon_c = canonicalize_url(c.url)
                if canon_c:
                    existing.add((company.company_key, canon_c))
        for v in verified:
            canon_v = canonicalize_url(v.evidence_url)
            if canon_v:
                existing.add((company.company_key, canon_v))

        has_hi = any(s.signal_type in _HIGH_INTENT_TYPES for s in verified)
        if not has_hi:
            fb_cands, fb_ok = await search_searxng_fallback(
                company,
                search_fetcher=self.search_fetcher,
                turn=service.turn,
                max_queries=2,
            )
            if fb_cands:
                fb_verified, fb_v_ok = await self.verifier.verify_company_batch(
                    company, fb_cands, turn=service.turn, existing_keys=existing
                )
                verified.extend(fb_verified)
                ok = ok and fb_ok and fb_v_ok
            else:
                ok = ok and fb_ok

        def save(conn):
            _, hi_inserted = save_verified_signals(conn, company.company_key, verified, record_check=ok)
            if hi_inserted > 0 and company.company_id is not None:
                tickets.refresh_leads_for_company(conn, company.company_id)

        return save


def make_service(dsn: str | None = None, slots: int | None = None, **kwargs) -> Service:
    collector = SignalCollector(**kwargs)
    svc = Service(
        "signal-collector",
        {"signal_feed": collector.handle_feed, "signal_company": collector.handle_company},
        on_failed={"signal_company": give_up_company, "signal_feed": give_up_feed},
        every=[
            (300, planner.top_up),
            (900, lambda conn: planner.schedule_due_feeds(conn, collector.feeds_path)),
        ],
        slots=slots or int(os.environ.get("SIGNAL_COLLECTOR_SLOTS", "4")),
        dsn=dsn,
    )
    collector.bind_service(svc)
    return svc


async def main() -> None:
    await make_service().run()


if __name__ == "__main__":
    start(main())
