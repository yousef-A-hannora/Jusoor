"""Tests for Jusoor's 24/7 Buying-Signal Collector (Phases 1-3 + P0/P1/P2 review regressions + live Postgres).

Run:
    .\\.venv\\Scripts\\python.exe -m tests.test_signal_collector
"""

from __future__ import annotations

import asyncio
import email.message
import io
import os
import sys
import tempfile
import types
import urllib.error
import urllib.request
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import patch

import psycopg
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

load_dotenv(ROOT / ".env")
os.environ["OPENROUTER_API_KEY"] = ""

from agents.scorer.prompts import SIGNAL_VERIFY_PROMPT  # noqa: E402
from agents.signal_collector import (  # noqa: E402
    CompanyTarget,
    EntityMatcher,
    FetchResult,
    PoliteFetcher,
    RawCandidate,
    SignalVerifier,
    canonicalize_url,
     planner,
)
from agents.signal_collector.connectors.company_site import (  # noqa: E402
    bilingual_queries_for,
    extract_site_links,
    extract_url_date,
    probe_company_site,
    search_searxng_fallback,
)
from agents.signal_collector.connectors.rss_news import (  # noqa: E402
    match_feed_items,
    parse_feed_xml,
    parse_sitemap_index,
)
from agents.signal_collector.http import _decode_body  # noqa: E402
from agents.signal_collector.service import (  # noqa: E402
    SignalCollector,
    give_up_company,
    give_up_feed,
    is_site_blocked,
    load_company,
    load_existing_signal_keys,
    load_feed_state,
    make_service,
    record_blocked_site,
)
from shared import llm, mq  # noqa: E402
from shared.db.setup import connect  # noqa: E402
from shared.service import Later  # noqa: E402

FAIL: list[str] = []
REF_DATE = date(2026, 12, 28)


def check(cond: bool, msg: str) -> None:
    print(("ok   " if cond else "FAIL ") + msg)
    if not cond:
        FAIL.append(msg)


def run(coro):
    return asyncio.run(coro)


def _sample_companies() -> list[CompanyTarget]:
    return [
        CompanyTarget(1, "d:juhayna.com|EG", "Juhayna Food Industries", "EG", "6th of October", "juhayna.com", "https://www.juhayna.com", "شركة جهينة للصناعات الغذائية"),
        CompanyTarget(2, "d:almarai.com|SA", "Almarai Company", "SA", "Riyadh", "almarai.com", "https://www.almarai.com", "شركة المراعي"),
        CompanyTarget(3, "d:covertina.com|EG", "Covertina Confectionery", "EG", "Obour City", "covertina.com", "https://www.covertina.com", "كوفرتينا"),
        CompanyTarget(4, "d:nilefoods.eg|EG", "Nile Food Trading", "EG", "Cairo", "nilefoods.eg", "https://nilefoods.eg", "النيل للصناعات الغذائية"),
        CompanyTarget(5, "d:nilefoods2.eg|EG", "Nile Food Trading", "EG", "Cairo", "nilefoods2.eg", "https://nilefoods2.eg", "النيل للصناعات الغذائية"),
        CompanyTarget(6, "d:sadafco.com|SA", "Saudia Dairy and Foodstuff Company", "SA", "Jeddah", "sadafco.com", "https://www.sadafco.com", "سدافكو"),
        CompanyTarget(7, "d:savola.com|SA", "Savola Group", "SA", "Jeddah", "savola.com", "https://www.savola.com", "مجموعة صافولا"),
        CompanyTarget(8, "d:cpg.com.eg|EG", "Cairo Poultry Group", "EG", "Giza", "cpg.com.eg", "https://www.cpg.com.eg", "القاهرة للدواجن"),
        CompanyTarget(9, "d:rayafoods.org|EG", "Raya Foods", "EG", "Sadat City", "rayafoods.org", "https://www.rayafoods.org", "راية للأغذية"),
        CompanyTarget(10, "d:watania.com|EG", "Watania Plastics", "EG", "Cairo", "www.watania.com", "https://www.watania.com", None),
        CompanyTarget(11, "d:egyptfoods.eg|EG", "Egypt Foods", "EG", "Cairo", "egyptfoods.eg", "https://egyptfoods.eg", None),
        CompanyTarget(12, "d:manamapack.bh|BH", "Manama Pack", "BH", "Manama", "manamapack.bh", "https://manamapack.bh", None),
        CompanyTarget(13, "d:dohadairy.qa|QA", "Doha Dairy", "QA", "Doha", "dohadairy.qa", "https://dohadairy.qa", None),
        CompanyTarget(14, "d:soharsteel.om|OM", "Muscat Sohar Industrial", "OM", "Muscat", "soharsteel.om", "https://soharsteel.om", None),
        CompanyTarget(15, "d:petrapack.jo|JO", "Petra Pack", "JO", "Amman", "petrapack.jo", "https://petrapack.jo", None),
        CompanyTarget(16, "d:jbtmarel.com|MENA", "JBT Marel", "AE", "Dubai", "jbtmarel.com", "https://jbtmarel.com", None),
    ]


def test_http_and_polite_fetcher() -> None:
    print("\n-- PoliteFetcher (P0-2 domain norm & async cb, P1-1 urllib 503, P1-7 strip/locks/bounds/stream, P2-9 charset)")
    blocked_log: list[tuple[str, str, int, str]] = []
    calls: list[str] = []

    def fake_transport(url: str, headers: dict[str, str], timeout: float) -> FetchResult:
        calls.append(url)
        if url.endswith("/robots.txt"):
            if "denied.example" in url:
                return FetchResult(url, url, 200, "ok", text="User-agent: *\nDisallow: /private/\nCrawl-delay: 0\n")
            return FetchResult(url, url, 404, "dead")
        if "blocked.example" in url:
            return FetchResult(url, url, 403, "bot_blocked", error="http_403")
        if "cond.example" in url and headers.get("If-None-Match") == '"v1"':
            return FetchResult(url, url, 304, "not_modified", etag='"v1"')
        if "ok.example" in url:
            return FetchResult(url, url, 200, "ok", text="<html><title>News</title></html>", etag='"v1"')
        return FetchResult(url, url, 404, "dead")

    async def async_on_block(dom: str, u: str, s: int, r: str) -> None:
        await asyncio.sleep(0)
        blocked_log.append((dom, u, s, r))

    async_blocked_set = {"preblocked.example"}

    async def async_is_blocked(dom: str) -> bool:
        await asyncio.sleep(0)
        return dom in async_blocked_set

    fetcher = PoliteFetcher(
        min_delay=0.0,
        cache_max=32,
        transport=fake_transport,
        is_blocked_cb=async_is_blocked,
        on_blocked_cb=async_on_block,
    )
    # P1-7: url.strip() reassigned before passing to transport
    r_ok = run(fetcher.fetch("  https://ok.example/feed.xml \n"))
    check(r_ok.outcome == "ok" and r_ok.url == "https://ok.example/feed.xml" and calls[-1] == "https://ok.example/feed.xml", "fetch() strips whitespace from URL before robots/transport")
    r_304 = run(fetcher.fetch("https://cond.example/feed.xml", etag='"v1"'))
    check(r_304.outcome == "not_modified", "conditional GET returns not_modified on 304")
    r_rob = run(fetcher.fetch("https://denied.example/private/secret"))
    check(r_rob.outcome == "robots_denied", "robots.txt Disallow is respected")

    # P0-2: www.blocked.example normalizes to 'blocked.example', blocking bare blocked.example too
    r_blk = run(fetcher.fetch("https://www.blocked.example/news"))
    check(r_blk.outcome == "bot_blocked" and len(blocked_log) == 1 and blocked_log[0][0] == "blocked.example", "403 normalizes www. domain and awaits async on_blocked_cb")
    before_calls = len(calls)
    r_blk2 = run(fetcher.fetch("https://blocked.example/other"))
    check(r_blk2.outcome == "bot_blocked" and len(calls) == before_calls, "bare domain skipped after www. domain blocked")
    r_pre = run(fetcher.fetch("https://www.preblocked.example/page"))
    check(r_pre.outcome == "bot_blocked" and r_pre.error == "site_in_blocked_list" and len(calls) == before_calls, "async is_blocked_cb checked with normalized domain")

    # P1-7: per-origin robots lock deduplicates concurrent /robots.txt fetches + bounded caches
    rob_hits = 0

    def slow_robots_transport(url: str, _h: dict[str, str], _t: float) -> FetchResult:
        nonlocal rob_hits
        if url.endswith("/robots.txt"):
            rob_hits += 1
            import time as _tmod
            _tmod.sleep(0.03)
            return FetchResult(url, url, 200, "ok", text="User-agent: *\nAllow: /\n")
        return FetchResult(url, url, 200, "ok", text="ok")

    lock_fetcher = PoliteFetcher(min_delay=0.0, cache_max=32, transport=slow_robots_transport)

    async def _concurrent_same_origin():
        await asyncio.gather(
            lock_fetcher.fetch("https://race.example/a"),
            lock_fetcher.fetch("https://race.example/b"),
            lock_fetcher.fetch("https://race.example/c"),
        )

    run(_concurrent_same_origin())
    check(rob_hits == 1, f"per-origin robots lock deduplicated 3 concurrent fetches to 1 ({rob_hits})")

    for i in range(45):
        run(lock_fetcher.fetch(f"https://host{i}.example/p"))
    check(len(lock_fetcher._robots) <= 32 and len(lock_fetcher._robots_locks) <= 32, "bounded LRU caches evict entries beyond cache_max")

    # P1-7: streaming byte cap in httpx2 branch
    stream_chunks_read = 0

    class _FakeStreamResp:
        status_code = 200
        url = "https://stream.example/huge"
        headers = {"content-type": "text/html; charset=utf-8"}
        encoding = "utf-8"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def iter_bytes(self):
            nonlocal stream_chunks_read
            for _ in range(20):
                stream_chunks_read += 1
                yield b"A" * 600

    class _FakeHttpxClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def stream(self, method: str, url: str):
            return _FakeStreamResp()

    import agents.signal_collector.http as sc_http_mod
    fake_httpx2 = types.SimpleNamespace(Client=_FakeHttpxClient)
    stream_fetcher = PoliteFetcher(min_delay=0.0, max_bytes=1000)
    with patch.dict(sys.modules, {"httpx2": fake_httpx2}), patch.object(sc_http_mod, "_assert_public_url", lambda u: None):
        r_stream = run(stream_fetcher.fetch("https://stream.example/huge", respect_robots=False))
    check(r_stream.outcome == "ok" and len(r_stream.text) == 1000 and stream_chunks_read == 2, f"httpx2 streaming stops reading at max_bytes (chunks={stream_chunks_read})")

    # P1-1: urllib 503 challenge detection vs plain 503 + P2-9 windows-1256 charset decoding
    ar_phrase = "شركة جهينة تفتتح مصنع جديد"
    cp1256_bytes = ar_phrase.encode("windows-1256")
    check(_decode_body(cp1256_bytes, "text/html; charset=windows-1256") == ar_phrase, "windows-1256 charset decoded cleanly")

    def _raise_503_challenge(req, timeout=None, context=None):
        hdrs = email.message.Message()
        hdrs["Content-Type"] = "text/html; charset=utf-8"
        body = io.BytesIO(b"<html><head><title>Just a moment...</title></head><body>Cloudflare</body></html>")
        raise urllib.error.HTTPError(req.full_url, 503, "Service Unavailable", hdrs, body)

    def _raise_503_plain(req, timeout=None, context=None):
        hdrs = email.message.Message()
        hdrs["Content-Type"] = "text/plain"
        body = io.BytesIO(b"Backend maintenance window, retry tonight.")
        raise urllib.error.HTTPError(req.full_url, 503, "Service Unavailable", hdrs, body)

    class _FakeOpener:
        def __init__(self, fn):
            self._fn = fn
        def open(self, req, timeout=None):
            return self._fn(req, timeout=timeout)

    urllib_fetcher = PoliteFetcher(min_delay=0.0)
    with patch.dict(sys.modules, {"httpx2": None}), \
         patch.object(sc_http_mod, "_assert_public_url", lambda u: None), \
         patch.object(urllib.request, "build_opener", return_value=_FakeOpener(_raise_503_challenge)):
        r_503_cf = run(urllib_fetcher.fetch("https://cf503.example/news", respect_robots=False))
    with patch.dict(sys.modules, {"httpx2": None}), \
         patch.object(sc_http_mod, "_assert_public_url", lambda u: None), \
         patch.object(urllib.request, "build_opener", return_value=_FakeOpener(_raise_503_plain)):
        r_503_ok = run(urllib_fetcher.fetch("https://maint503.example/news", respect_robots=False))
    check(r_503_cf.outcome == "bot_blocked", "urllib 503 challenge HTML classified as bot_blocked")
    check(r_503_ok.outcome == "dead", "urllib plain 503 maintenance classified as dead")


def test_entity_matcher() -> None:
    print("\n-- EntityMatcher (P0-3 strict tickers, P1-2 token index, P1-3 8-country geo, w-domain, generic nouns)")
    matcher = EntityMatcher(
        _sample_companies(),
        ticker_map={**{"WATA": "www.watania.com"}},
    )

    # Domain & www.w... regression (P1-3)
    m_dom = matcher.match("Some article", url="https://www.juhayna.com/news/2026")
    check(m_dom is not None and m_dom.method == "domain" and m_dom.company.company_key == "d:juhayna.com|EG", "exact domain match")
    m_w = matcher.match("Watania ticker (WATA) expands")
    check(m_w is not None and m_w.company.company_key == "d:watania.com|EG", "www.watania.com not mangled by lstrip('www.')")

    # P0-3: Numeric & alphabetic ticker precision
    check(matcher.match("Saudi Vision 2050 targets sustainable food production in Riyadh") is None, "numeric ticker 2050 does NOT match 'Vision 2050'")
    check(matcher.match("Plant produces 2280 tons of milk in Saudi Arabia") is None, "numeric ticker 2280 does NOT match '2280 tons'")
    m_tasi = matcher.match("Savola (Tadawul: 2050) announces new food plant")
    check(m_tasi is not None and m_tasi.method == "ticker" and m_tasi.company.company_key == "d:savola.com|SA", "numeric ticker matches explicit 'Tadawul: 2050'")
    m_tasi_ar = matcher.match("أعلنت الشركة (تداول: 2050) عن خط إنتاج جديد")
    check(m_tasi_ar is not None and m_tasi_ar.method == "ticker" and m_tasi_ar.company.company_key == "d:savola.com|SA", "numeric ticker matches Arabic 'تداول: 2050'")
    m_sr = matcher.match("Shares of 2280.SR rose after capex news")
    check(m_sr is not None and m_sr.method == "ticker" and m_sr.company.company_key == "d:almarai.com|SA", "numeric ticker matches '2280.SR'")
    m_hint = matcher.match("Quarterly filing", ticker_hint="2050")
    check(m_hint is not None and m_hint.method == "ticker" and m_hint.company.company_key == "d:savola.com|SA", "numeric ticker matches explicit ticker_hint")

    check(matcher.match("POULtry production rises across Cairo and Giza") is None, "alphabetic ticker POUL does NOT match 'POULtry'")
    check(matcher.match("POUL production report in Egypt") is None, "bare uppercase POUL without ticker context rejected")
    check(matcher.match("Company (jufo) lowercase parens in Egypt") is None, "lowercase '(jufo)' rejected")
    m_jufo = matcher.match("Company (JUFO) reported strong revenue growth in Egypt")
    check(m_jufo is not None and m_jufo.method == "ticker" and m_jufo.company.company_key == "d:juhayna.com|EG", "uppercase '(JUFO)' matched")
    m_egx = matcher.match("Disclosure for EGX: POUL regarding feed mill")
    check(m_egx is not None and m_egx.method == "ticker" and m_egx.company.company_key == "d:cpg.com.eg|EG", "'EGX: POUL' matched")
    m_ca = matcher.match("Reuters update on RAYA.CA frozen line")
    check(m_ca is not None and m_ca.method == "ticker" and m_ca.company.company_key == "d:rayafoods.org|EG", "'RAYA.CA' matched")

    # P1-3: Generic nouns never match single_strong, while exact full name still matches via Step 3
    check(matcher.match(" Frozen foods demand surges in Cairo, Egypt ") is None, "generic noun 'foods' does NOT match 'Egypt Foods'")
    m_exact_gen = matcher.match("Egypt Foods opens new snack factory in Cairo")
    check(m_exact_gen is not None and m_exact_gen.company.company_key == "d:egyptfoods.eg|EG", "exact full name 'Egypt Foods' + geo still matches in Step 3")

    # P1-3: All 8 countries supported in prose; bare 2-letter ISO codes ('eg', 'sa') do NOT match prose
    check(matcher.match("Almarai tests products, e.g., yogurt in Brazil") is None, "prose 'e.g.' does not trigger EG geo")
    check(matcher.match("Covertina partners with Brasil Foods S.A. in Sao Paulo") is None, "prose 'S.A.' does not trigger SA/EG geo")
    check(matcher.match("Manama Pack installs new line in Bahrain") is not None, "BH (Bahrain) geo supported")
    check(matcher.match("Doha Dairy expands cold store in Qatar") is not None, "QA (Qatar) geo supported")
    check(matcher.match("Muscat Sohar Industrial commissions furnace in Oman") is not None, "OM (Oman) geo supported")
    check(matcher.match("Petra Pack opens corrugated plant in Jordan") is not None, "JO (Jordan) geo supported")
    check(matcher.match("Manama Pack expands facility", country_hint="BH") is not None, "2-letter country_hint='BH' normalized cleanly")

    # Existing AR/ambiguity/country-mismatch checks
    m_ar = matcher.match("كوفرتينا تستهدف إنتاج 40 ألف طن سنويا في مصر", country_hint="EG")
    check(m_ar is not None and m_ar.method == "name_country" and m_ar.company.company_key == "d:covertina.com|EG", "Arabic name+country match")
    check(matcher.match("Nile Food Trading expands in Cairo, Egypt", country_hint="EG") is None, "ambiguous duplicate company returns None (zero-guess)")
    check(matcher.match("Almarai news in Brazil only", country_hint="BR") is None, "country mismatch rejected")


def test_verifier_and_canonicalize() -> None:
    print("\n-- SignalVerifier (P0-6 max_tokens, P0-7 url dedup, P0-8 +1d TZ, P2-1 None conf, P2-2 prompt, P2-4 canon)")
    check("evidence" in SIGNAL_VERIFY_PROMPT, "SIGNAL_VERIFY_PROMPT documents optional 'evidence' field")
    check(
        canonicalize_url("HTTPS://Example.COM:443/news/a?utm_source=x&z=9&id=7&fbclid=z#top")
        == "https://example.com/news/a?id=7&z=9",
        "canonicalize_url strips :443, tracking params, fragments, and sorts query params",
    )
    check(
        canonicalize_url("http://example.com:80/path?b=2&a=1") == "http://example.com/path?a=1&b=2",
        "canonicalize_url strips :80 and sorts query params",
    )

    comps = _sample_companies()
    verifier = SignalVerifier(reference_date=REF_DATE, batch_size=6)
    cands = [
        RawCandidate(
            company=comps[2],
            url="https://www.foodtodayeg.com/covertina?utm_source=rss",
            title="كوفرتينا تستهدف إنتاج 40 ألف طن",
            text="صفقة إستحواذ وتوسع لمصنع كوفرتينا؛ تواصل مع ahmed.ali@gmail.com أو +201001234567",
            source="foodtodayeg.com",
            source_kind="feed_news",
            published_date="2026-12-29",  # P0-8: +1 day UTC/MENA midnight tolerance!
            default_signal_type="expansion",
        ),
        RawCandidate(
            company=comps[2],
            url="https://www.foodtodayeg.com/future-too-far",
            title="Covertina 2026-12-30 article",
            text="Dated +2 days ahead of reference_date",
            source="foodtodayeg.com",
            source_kind="feed_news",
            published_date="2026-12-30",  # +2 days -> must be dropped
        ),
        RawCandidate(
            company=comps[2],
            url="https://www.foodtodayeg.com/already-known?fbclid=123",
            title="Covertina already stored under new_product",
            text="Covertina launched a new chocolate bar line in Obour City",
            source="foodtodayeg.com",
            source_kind="company_site",
            published_date="2026-12-10",
            default_signal_type=None,  # P0-7: Track B None default_signal_type must still dedup!
        ),
        RawCandidate(
            company=comps[2],
            url="https://www.foodtodayeg.com/old-2022",
            title="Covertina 2022 old article",
            text="Old expansion news from 2022",
            source="foodtodayeg.com",
            source_kind="feed_news",
            published_date="2022-05-01",
        ),
        RawCandidate(
            company=comps[2],
            url="https://example.com/placeholder",
            title="Placeholder",
            text="Placeholder should be dropped",
            source="example.com",
            source_kind="feed_news",
            published_date="2026-12-01",
        ),
    ]
    existing_pairs = {("d:covertina.com|EG", "https://www.foodtodayeg.com/already-known")}
    staged = verifier.prefilter(cands, existing_keys=existing_pairs)
    check(len(staged) == 1 and staged[0]["url"] == "https://www.foodtodayeg.com/covertina", "prefilter allows +1d timezone date, drops +2d/2022/placeholder, and deduplicates (company_key, canonical_url)")
    check("ahmed.ali@gmail.com" not in staged[0]["text"] and "01001234567" not in staged[0]["text"], "prefilter scrubs PII emails/phones")

    models_seen: list[str] = []
    tokens_seen: list[int] = []
    turns_seen: list[str] = []

    async def fake_turn(name: str):
        turns_seen.append(name)

    async def fake_ask(_sys: str, _data: dict[str, Any], model: str | None = None, max_tokens: int = 900, **_kw):
        models_seen.append(model or "")
        tokens_seen.append(max_tokens)
        if len(models_seen) == 1:
            raise ValueError("primary blip")
        return {
            "results": [{
                "id": 1,
                "same_company": True,
                "is_event": True,
                "type": "expansion",
                "role": "buyer",
                "date": "2026-12-29",
                "evidence": "Covertina targets 40,000 tons/year following acquisition",
                "quote": "كوفرتينا تستهدف انتاج 40 الف طن",
                "confidence": 0.91,
            }]
        }

    with patch.object(llm, "available", return_value=True), patch.object(llm, "ask_json", side_effect=fake_ask):
        ver, ok = run(verifier.verify_company_batch(comps[2], cands, turn=fake_turn, existing_keys=existing_pairs))
    check(ok and len(ver) == 1, "verify_company_batch succeeds via fallback retry with +1d date")
    check(ver[0].verifier_model == "openai/gpt-4.1-mini", "records fallback verifier_model")
    check(ver[0].confidence == 0.91, "valid LLM confidence persisted accurately")
    check(tokens_seen == [1200, 1200], f"max_tokens=1200 for 1-item chunk ({tokens_seen})")
    check(all(t == "llm:signal_check" for t in turns_seen) and len(turns_seen) == 2, "uses dedicated llm:signal_check limit")

    # Verify max_tokens scales with chunk size (6 items -> 6 * 260 = 1560)
    six_cands = [
        RawCandidate(
            company=comps[2],
            url=f"https://www.foodtodayeg.com/item-{i}",
            title=f"Covertina expansion item {i}",
            text=f"Covertina announced expansion phase {i} in Obour City.",
            source="foodtodayeg.com",
            source_kind="feed_news",
            published_date="2026-12-15",
        )
        for i in range(6)
    ]
    scaled_tokens: list[int] = []

    async def fake_ask_scale(_sys: str, _data: dict[str, Any], model: str | None = None, max_tokens: int = 900, **_kw):
        scaled_tokens.append(max_tokens)
        return {"results": []}

    with patch.object(llm, "available", return_value=True), patch.object(llm, "ask_json", side_effect=fake_ask_scale):
        run(verifier.verify_company_batch(comps[2], six_cands))
    check(scaled_tokens == [1560], f"max_tokens scales to 260*len(chunk)=1560 for 6 candidates ({scaled_tokens})")


def test_feeds_and_company_site() -> None:
    print("\n-- Feeds & Company Site (P0-5 sitemapindex/urlset sort, P0-8 URL dates, P1-3 OEM hijack/img, P1-4 AR SearXNG, P1-5 guid/link, P1-6 fast-fail)")
    comps = _sample_companies()
    matcher = EntityMatcher(comps)

    # P1-5: <guid> before <link> + P1-3: <img src> ignored while <a href> kept
    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>Test</title>
      <item>
        <guid isPermaLink="false">urn:uuid:non-http-guid-first</guid>
        <title>Generic dairy update in Saudi Arabia</title>
        <link>https://www.zawya.com/en/almarai-meat</link>
        <description>&lt;p&gt;&lt;img src="https://www.juhayna.com/logo.png"/&gt; Read &lt;a href="https://www.almarai.com/ir/plant"&gt;announcement&lt;/a&gt;.&lt;/p&gt;</description>
        <pubDate>Mon, 23 Nov 2026 08:00:00 GMT</pubDate>
      </item>
    </channel></rss>"""
    rss_items = parse_feed_xml(rss_xml)
    check(len(rss_items) == 1 and rss_items[0].url == "https://www.zawya.com/en/almarai-meat", "_child_text picks <link> over preceding non-http <guid>")
    check(rss_items[0].outbound_urls == ("https://www.almarai.com/ir/plant",), "outbound_urls extracts <a href> only and ignores <img src>")

    # P1-3: OEM / publisher domain hijacking prevented when feed_url host is in core.companies (jbtmarel.com)
    oem_rss = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
      <item>
        <title>Almarai orders aseptic filling line in Riyadh</title>
        <link>https://jbtmarel.com/news/almarai-filling-line</link>
        <description>&lt;a href="https://jbtmarel.com/products"&gt;Equipment&lt;/a&gt; for Almarai in Saudi Arabia.</description>
        <pubDate>Tue, 01 Dec 2026 09:00:00 GMT</pubDate>
      </item>
      <item>
        <title>JBT Marel internal dividend notice</title>
        <link>https://jbtmarel.com/news/general-corporate-note</link>
        <description>General global update with no customer.</description>
        <pubDate>Tue, 01 Dec 2026 09:00:00 GMT</pubDate>
      </item>
    </channel></rss>"""
    oem_items = parse_feed_xml(oem_rss)
    oem_matched = match_feed_items(
        oem_items,
        matcher,
        source="jbt_marel_news_sitemap",
        feed_url="https://jbtmarel.com/sitemap_index.xml",
    )
    check(
        len(oem_matched) == 1 and oem_matched[0].company.company_key == "d:almarai.com|SA",
        "match_feed_items excludes feed's own OEM domain from hijacking items to JBT Marel",
    )

    # P0-5: parse_sitemap_index & <urlset> sorted by lastmod DESC (undated last)
    sm_index_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
      <sitemap><loc>https://jbtmarel.com/sm-undated.xml</loc></sitemap>
      <sitemap><loc>https://jbtmarel.com/sm-2024.xml</loc><lastmod>2024-05-01</lastmod></sitemap>
      <sitemap><loc>https://jbtmarel.com/sm-2026-dec.xml</loc><lastmod>2026-12-20</lastmod></sitemap>
      <sitemap><loc>https://jbtmarel.com/sm-2026-nov.xml</loc><lastmod>2026-11-10</lastmod></sitemap>
    </sitemapindex>"""
    idx_urls = parse_sitemap_index(sm_index_xml, max_sitemaps=3)
    check(
        idx_urls == [
            "https://jbtmarel.com/sm-2026-dec.xml",
            "https://jbtmarel.com/sm-2026-nov.xml",
            "https://jbtmarel.com/sm-2024.xml",
        ],
        f"parse_sitemap_index sorts child sitemaps by lastmod DESC with undated last ({idx_urls})",
    )

    urlset_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
      <url><loc>https://www.juhayna.com/news/old-first</loc><lastmod>2019-01-01</lastmod></url>
      <url><loc>https://www.juhayna.com/news/undated</loc></url>
      <url><loc>https://www.juhayna.com/news/newest</loc><lastmod>2026-12-15</lastmod></url>
      <url><loc>https://www.juhayna.com/news/mid</loc><lastmod>2026-10-01</lastmod></url>
    </urlset>"""
    sm_sorted = parse_feed_xml(urlset_xml, max_items=2)
    check(
        [i.url for i in sm_sorted] == ["https://www.juhayna.com/news/newest", "https://www.juhayna.com/news/mid"],
        "urlset sorts by published_date DESC before slicing [:max_items]",
    )

    # P0-8: extract_url_date ignores bare 4-digit years (/news/new-line-2026, /vision-2030)
    check(extract_url_date("https://www.juhayna.com/news/new-line-2026") is None, "bare year in '/news/new-line-2026' is NOT treated as date")
    check(extract_url_date("https://www.almarai.com/news/vision-2030") is None, "bare year in '/news/vision-2030' is NOT treated as future 2030 date")
    check(extract_url_date("https://www.juhayna.com/news/2026/11/23/new-line") == date(2026, 11, 23), "YYYY/MM/DD extracted from URL")
    check(extract_url_date("https://www.juhayna.com/news/2026-11/new-line") == date(2026, 11, 1), "YYYY-MM extracted from URL")

    site_html = '<a href="/news/vision-2030-expansion">Company opens new production line for Vision 2030</a>'
    site_cands = run(probe_company_site(
        comps[1],
        PoliteFetcher(min_delay=0.0, transport=lambda u, _h, _t: FetchResult(u, u, 200, "ok", text=site_html) if u.endswith("/news") else FetchResult(u, u, 404, "dead")),
    ))
    check(len(site_cands) == 1 and site_cands[0].published_date is None, "probe_company_site keeps Vision 2030 URL undated so Stage 1 does not drop it as future-dated")

    # P1-6: probe_company_site fast-fails on timeout / tls_error / bot_blocked
    timeout_paths: list[str] = []

    def timeout_transport(url: str, _h: dict[str, str], _t: float) -> FetchResult:
        if not url.endswith("/robots.txt"):
            timeout_paths.append(url)
        return FetchResult(url, url, 0, "timeout", error="timed out")

    _ = run(probe_company_site(comps[0], PoliteFetcher(min_delay=0.0, transport=timeout_transport)))
    check(len(timeout_paths) == 1, f"probe_company_site fast-fails on first timeout ({len(timeout_paths)} probe instead of 5)")

    # P1-4 & P1-6: search_searxng_fallback matches external Arabic articles via company_name_ar & tracks all_ok
    def ar_only_search(q: str) -> list[dict[str, Any]]:
        if "توسع" in q:
            return [{
                "title": "شركة جهينة للصناعات الغذائية تفتتح مصنع جديد في مصر",
                "content": "أعلنت شركة جهينة للصناعات الغذائية عن توسع كبير في أكتوبر 2026.",
                "url": "https://amwalalghad.com/2026/12/juhayna-plant",
                "publishedDate": "2026-12-12",
            }]
        return []

    ar_cands, ar_ok = run(search_searxng_fallback(comps[0], search_fetcher=ar_only_search))
    check(ar_ok and len(ar_cands) == 1 and "amwalalghad.com" in ar_cands[0].url, "SearXNG fallback matches external Arabic news via company_name_ar")

    q_count = 0

    def partial_fail_search(q: str) -> list[dict[str, Any]]:
        nonlocal q_count
        q_count += 1
        if q_count == 1:
            return [{
                "title": "Juhayna Food Industries opens new factory in Egypt",
                "content": "Expansion in 6th of October.",
                "url": "https://dailynewsegypt.com/juhayna-factory",
            }]
        raise ConnectionError("SearXNG blip on query 2")

    part_cands, part_ok = run(search_searxng_fallback(comps[0], search_fetcher=partial_fail_search))
    check(not part_ok and len(part_cands) == 1, "SearXNG fallback returns (partial_cands, all_ok=False) when 2nd query fails")

    ar_row_comp = CompanyTarget(99, "n:ar_only|EG", "شركة الدلتا للتعبئة", "EG", "Cairo")
    ar_qs = bilingual_queries_for(ar_row_comp)
    check(len(ar_qs) == 2 and "شركة الدلتا للتعبئة" in ar_qs[1], "Arabic-script company_name used automatically in Arabic query")


class _TxService:
    """In-transaction Service stand-in executing every service.db(fn, *args) on one rolled-back Postgres connection."""

    def __init__(self, conn):
        self.conn = conn
        self.turns: list[str] = []

    async def db(self, fn, *args):
        return fn(self.conn, *args)

    async def turn(self, limit_name: str):
        self.turns.append(limit_name)


def test_live_postgres_integration() -> None:
    print("\n-- Live Postgres Integration (rolled-back transaction: P0-1, P0-2, P0-4, P0-5, P0-7, P1-2, P1-6, P1-8, P2-5..7)")
    sentinel_domain = "zz-phase1-test-block.example.eg"
    sentinel_feed = "zz_phase1_test_sitemap_feed"
    sentinel_key_1 = "zz_test:alpha_pack|EG"
    sentinel_key_2 = "zz_test:beta_arabic|EG"

    with connect() as conn:
        with conn.transaction():
            # 1. P0-1: work.jobs accepts 'signal_feed' and 'signal_company' and rejects unknown kinds
            mq.put(conn, "signal_feed", sentinel_feed, priority=3)
            mq.put(conn, "signal_company", "99999901", priority=1)
            claimed_1 = mq.claim(conn, ("signal_feed",), "test-worker")
            claimed_2 = mq.claim(conn, ("signal_company",), "test-worker")
            check(
                claimed_1 is not None and claimed_1["key"] == sentinel_feed
                and claimed_2 is not None and claimed_2["key"] == "99999901",
                "Postgres work.jobs accepts and claims 'signal_feed' & 'signal_company'",
            )
            mq.finish(conn, claimed_1)
            mq.finish(conn, claimed_2)

            invalid_rejected = False
            try:
                with conn.transaction():
                    conn.execute("INSERT INTO work.jobs (kind, key) VALUES ('not_a_valid_kind', 'x')")
            except psycopg.errors.CheckViolation:
                invalid_rejected = True
            check(invalid_rejected, "work.jobs jobs_kind_check still rejects invalid job kinds")

            # 2. Seed isolated test companies (1 English B2B gold, 1 Arabic-named B2B gold)
            cid_1 = conn.execute(
                """INSERT INTO core.companies
                       (company_key, normalized_name, company_name, country, city, industry,
                        domain, website, outreach_readiness, data_level)
                   VALUES (%s, 'alphapack industries', 'Alphapack Industries', 'EG', 'Cairo', 'Packaging',
                           'alphapack-test.eg', 'https://www.alphapack-test.eg', 'high', 'gold')
                   RETURNING company_id""",
                (sentinel_key_1,),
            ).fetchone()["company_id"]
            cid_2 = conn.execute(
                """INSERT INTO core.companies
                       (company_key, normalized_name, company_name, country, city, industry,
                        domain, website, outreach_readiness, data_level)
                   VALUES (%s, 'شركه بيتا للصناعات', 'شركة بيتا للصناعات', 'EG', 'Cairo', 'Food',
                           'betafood-test.eg', 'https://www.betafood-test.eg', 'high', 'gold')
                   RETURNING company_id""",
                (sentinel_key_2,),
            ).fetchone()["company_id"]

            loaded_ar = load_company(conn, cid_2)
            check(
                loaded_ar is not None and loaded_ar.company_name_ar == "شركة بيتا للصناعات",
                "load_company auto-populates company_name_ar when core.companies.company_name is Arabic",
            )

            # 3. P0-2: meta.blocked_sites live round-trip via SignalCollector + PoliteFetcher
            tx_svc = _TxService(conn)

            def block_transport(url: str, _h: dict[str, str], _t: float) -> FetchResult:
                if url.endswith("/robots.txt"):
                    return FetchResult(url, url, 404, "dead")
                return FetchResult(url, url, 403, "bot_blocked", error="http_403")

            col_block = SignalCollector(fetcher=PoliteFetcher(min_delay=0.0, transport=block_transport))
            col_block.bind_service(tx_svc)
            res_b1 = run(col_block.fetcher.fetch(f"https://www.{sentinel_domain}/news"))
            blk_row = conn.execute(
                "SELECT domain, block_kind, http_status, times_blocked, review_status FROM meta.blocked_sites WHERE domain = %s",
                (sentinel_domain,),
            ).fetchone()
            check(
                res_b1.outcome == "bot_blocked"
                and blk_row is not None
                and blk_row["block_kind"] == "forbidden"
                and blk_row["http_status"] == 403
                and blk_row["times_blocked"] == 1,
                "403 upserts normalized domain into Postgres meta.blocked_sites",
            )

            # Fresh PoliteFetcher with empty memory cache must consult Postgres meta.blocked_sites
            transport_hits = 0

            def counting_transport(url: str, _h: dict[str, str], _t: float) -> FetchResult:
                nonlocal transport_hits
                transport_hits += 1
                return FetchResult(url, url, 200, "ok", text="ok")

            col_fresh = SignalCollector(fetcher=PoliteFetcher(min_delay=0.0, transport=counting_transport))
            col_fresh.bind_service(tx_svc)
            res_b2 = run(col_fresh.fetcher.fetch(f"https://{sentinel_domain}/press"))
            check(
                res_b2.outcome == "bot_blocked" and res_b2.error == "site_in_blocked_list" and transport_hits == 0,
                "fresh PoliteFetcher honors Postgres meta.blocked_sites without network I/O",
            )

            record_blocked_site(conn, f"www.{sentinel_domain}", f"https://{sentinel_domain}/2", 429, "http_429")
            blk_row2 = conn.execute("SELECT block_kind, times_blocked FROM meta.blocked_sites WHERE domain = %s", (sentinel_domain,)).fetchone()
            check(blk_row2["times_blocked"] == 2 and blk_row2["block_kind"] == "rate_limited", "repeat block increments times_blocked in meta.blocked_sites")

            conn.execute("UPDATE meta.blocked_sites SET review_status = 'allowed' WHERE domain = %s", (sentinel_domain,))
            check(not is_site_blocked(conn, sentinel_domain), "review_status='allowed' unblocks domain in is_site_blocked")

            # 4. P1-8: sync_feeds (enabled sync) & schedule_due_feeds (single SQL + exponential backoff + MAX_FEED_FAILURES)
            with tempfile.TemporaryDirectory() as tmpdir:
                yaml_path = Path(tmpdir) / "feeds.yaml"
                yaml_path.write_text(
                    "feeds:\n"
                    f"  - name: {sentinel_feed}\n"
                    "    kind: rss_news\n"
                    "    country: EG\n"
                    "    default_signal_type: expansion\n"
                    "    url: https://feedhost.example/sitemap_index.xml\n"
                    "    cadence_minutes: 60\n"
                    "    enabled: true\n"
                    "  - name: zz_phase1_toggle_feed\n"
                    "    kind: rss_news\n"
                    "    country: SA\n"
                    "    url: https://feedhost.example/rss2.xml\n"
                    "    cadence_minutes: 60\n"
                    "    enabled: true\n",
                    encoding="utf-8",
                )
                planner.sync_feeds(conn, yaml_path)
                # Flip zz_phase1_toggle_feed to enabled: false and verify sync_feeds updates enabled
                yaml_path.write_text(
                    yaml_path.read_text(encoding="utf-8").replace("    enabled: true\n", "    enabled: false\n", 1)
                    if False else
                    "feeds:\n"
                    f"  - name: {sentinel_feed}\n"
                    "    kind: rss_news\n"
                    "    country: EG\n"
                    "    default_signal_type: expansion\n"
                    "    url: https://feedhost.example/sitemap_index.xml\n"
                    "    cadence_minutes: 60\n"
                    "    enabled: true\n"
                    "  - name: zz_phase1_toggle_feed\n"
                    "    kind: rss_news\n"
                    "    country: SA\n"
                    "    url: https://feedhost.example/rss2.xml\n"
                    "    cadence_minutes: 60\n"
                    "    enabled: false\n",
                    encoding="utf-8",
                )
                planner.sync_feeds(conn, yaml_path)
                toggled = load_feed_state(conn, "zz_phase1_toggle_feed")
                check(toggled is not None and toggled["enabled"] is False, "sync_feeds syncs enabled=EXCLUDED.enabled")

                # Exponential backoff check: consecutive_failures=2 -> 60 * 2^2 = 240 mins required
                conn.execute(
                    """UPDATE analytics.signal_feed_state
                       SET consecutive_failures = 2, last_run_at = now() - interval '180 minutes'
                       WHERE feed_name = %s""",
                    (sentinel_feed,),
                )
                check(planner.schedule_due_feeds(conn, yaml_path) == 0, "schedule_due_feeds backs off (180m < 240m for 2 failures)")
                conn.execute(
                    "UPDATE analytics.signal_feed_state SET last_run_at = now() - interval '250 minutes' WHERE feed_name = %s",
                    (sentinel_feed,),
                )
                check(planner.schedule_due_feeds(conn, yaml_path) == 1, "schedule_due_feeds schedules feed once 240m backoff elapses")
                # Clean queued job from schedule_due_feeds test
                conn.execute("DELETE FROM work.jobs WHERE kind = 'signal_feed' AND key = %s", (sentinel_feed,))

                # 5. P0-4, P0-5, P1-2, P1-8, P2-7: End-to-end handle_feed with <sitemapindex>, ETag preservation on LLM failure, matcher cache
                conn.execute(
                    """UPDATE analytics.signal_feed_state
                       SET consecutive_failures = 0, etag = '"old-etag"', last_ok_at = NULL
                       WHERE feed_name = %s""",
                    (sentinel_feed,),
                )

                def feed_transport(url: str, _h: dict[str, str], _t: float) -> FetchResult:
                    if url.endswith("/robots.txt"):
                        return FetchResult(url, url, 404, "dead")
                    if url.endswith("/sitemap_index.xml"):
                        return FetchResult(
                            url, url, 200, "ok", etag='"new-etag"',
                            text="""<?xml version="1.0"?>
                            <sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
                              <sitemap><loc>https://feedhost.example/news-2026.xml</loc><lastmod>2026-12-27</lastmod></sitemap>
                            </sitemapindex>""",
                        )
                    if url.endswith("/news-2026.xml"):
                        return FetchResult(
                            url, url, 200, "ok",
                            text="""<?xml version="1.0"?>
                            <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
                              <url><loc>https://www.alphapack-test.eg/news/new-aseptic-line</loc><lastmod>2026-12-20</lastmod></url>
                            </urlset>""",
                        )
                    return FetchResult(url, url, 404, "dead")

                collector = SignalCollector(
                    fetcher=PoliteFetcher(min_delay=0.0, transport=feed_transport),
                    verifier=SignalVerifier(reference_date=REF_DATE),
                    feeds_path=yaml_path,
                    reference_date=REF_DATE,
                )

                # Run 1: LLM unavailable -> verification fails -> MUST NOT overwrite '"old-etag"'!
                with patch.object(llm, "available", return_value=False):
                    save_fn_fail = run(collector.handle_feed({"key": sentinel_feed}, tx_svc))
                assert save_fn_fail is not None
                save_fn_fail(conn)
                st_fail = load_feed_state(conn, sentinel_feed)
                check(
                    st_fail["etag"] == '"old-etag"'
                    and st_fail["last_ok_at"] is None
                    and st_fail["consecutive_failures"] == 1
                    and st_fail["last_error"] == "verification_failed",
                    "P0-4: handle_feed preserves old ETag and increments failure when LLM verification fails",
                )

                # Run 2: LLM succeeds -> signal saved, ETag advances to '"new-etag"', EntityMatcher cached!
                async def fake_feed_llm(_sys, _data, model=None, max_tokens=900, **_kw):
                    return {
                        "results": [{
                            "id": 1,
                            "same_company": True,
                            "is_event": True,
                            "type": "new_product",
                            "date": "2026-12-20",
                            "quote": "new aseptic line",
                            "confidence": 0.93,
                        }]
                    }

                with patch.object(EntityMatcher, "from_postgres", side_effect=AssertionError("should use cached EntityMatcher")), \
                     patch.object(llm, "available", return_value=True), \
                     patch.object(llm, "ask_json", side_effect=fake_feed_llm):
                    save_fn_ok = run(collector.handle_feed({"key": sentinel_feed}, tx_svc))
                assert save_fn_ok is not None
                save_fn_ok(conn)
                st_ok = load_feed_state(conn, sentinel_feed)
                check(
                    st_ok["etag"] == '"new-etag"' and st_ok["consecutive_failures"] == 0 and st_ok["last_ok_at"] is not None,
                    "P0-4/P0-5/P1-2: <sitemapindex> verified, ETag advanced on success, and cached EntityMatcher reused",
                )

                # P1-8: robots_denied / bot_blocked pauses feed immediately (consecutive_failures >= MAX_FEED_FAILURES)
                col_rob = SignalCollector(
                    fetcher=PoliteFetcher(
                        min_delay=0.0,
                        transport=lambda u, _h, _t: FetchResult(u, u, 200, "ok", text="User-agent: *\nDisallow: /\n")
                        if u.endswith("/robots.txt") else FetchResult(u, u, 200, "ok", text=""),
                    ),
                    feeds_path=yaml_path,
                )
                save_pause = run(col_rob.handle_feed({"key": sentinel_feed}, tx_svc))
                assert save_pause is not None
                save_pause(conn)
                st_paused = load_feed_state(conn, sentinel_feed)
                check(
                    st_paused["consecutive_failures"] >= planner.MAX_FEED_FAILURES
                    and "paused_robots_denied" in (st_paused["last_error"] or "")
                    and planner.schedule_due_feeds(conn, yaml_path) == 0,
                    "P1-8: robots_denied pauses feed at MAX_FEED_FAILURES so schedule_due_feeds stops retrying",
                )

            # 6. P0-7 & P1-6: handle_company raises Later when LLM down, deduplicates across site+SearXNG, and on_failed cooldown
            existing_db = load_existing_signal_keys(conn, [sentinel_key_1])
            check(
                (sentinel_key_1, "https://www.alphapack-test.eg/news/new-aseptic-line") in existing_db,
                "P0-7: load_existing_signal_keys returns (company_key, canonical_url) pairs",
            )

            searx_calls = 0

            def company_searx(q: str) -> list[dict[str, Any]]:
                nonlocal searx_calls
                searx_calls += 1
                return [
                    # Duplicate of site-probed non-high-intent URL -> must NOT be sent to LLM a second time!
                    {
                        "title": "Alphapack Industries listed disclosure in Cairo",
                        "content": "Alphapack Industries expansion review in Egypt.",
                        "url": "https://www.alphapack-test.eg/news/disclosure?utm_source=searx",
                    },
                    # Already in fact_signal under 'new_product' -> must ALSO be skipped in Stage 1!
                    {
                        "title": "Alphapack Industries new aseptic line in Cairo",
                        "content": "Alphapack Industries launches new line in Egypt.",
                        "url": "https://www.alphapack-test.eg/news/new-aseptic-line",
                    },
                    # Genuinely new URL -> only this 1 URL should be sent to LLM in SearXNG pass!
                    {
                        "title": "Alphapack Industries opens second factory in Cairo",
                        "content": "Alphapack Industries opens a new factory in Egypt.",
                        "url": "https://dailynewsegypt.com/alphapack-second-factory",
                        "publishedDate": "2026-12-22",
                    },
                ]

            comp_site_html = '<a href="/news/disclosure">Alphapack Industries annual press announcement</a>'
            col_comp = SignalCollector(
                fetcher=PoliteFetcher(
                    min_delay=0.0,
                    transport=lambda u, _h, _t: FetchResult(u, u, 200, "ok", text=comp_site_html)
                    if u.endswith("/news") else FetchResult(u, u, 404, "dead"),
                ),
                verifier=SignalVerifier(reference_date=REF_DATE),
                search_fetcher=company_searx,
                reference_date=REF_DATE,
            )

            # P1-6: LLM unavailable raises Later before hitting SearXNG
            raised_later = False
            with patch.object(llm, "available", return_value=False):
                try:
                    run(col_comp.handle_company({"key": str(cid_1)}, tx_svc))
                except Later:
                    raised_later = True
            check(raised_later and searx_calls == 0, "P1-6: handle_company raises Later when LLM unavailable without burning SearXNG")

            llm_urls_batched: list[list[str]] = []

            async def fake_comp_llm(_sys, data, model=None, max_tokens=900, **_kw):
                batch_urls = [r["url"] for r in data["results"]]
                llm_urls_batched.append(batch_urls)
                if batch_urls == ["https://www.alphapack-test.eg/news/disclosure"]:
                    # Return non-high-intent 'listed_company' so handle_company proceeds to SearXNG fallback
                    return {
                        "results": [{
                            "id": 1, "same_company": True, "is_event": True,
                            "type": "listed_company", "date": "2026-12-18",
                            "quote": "annual press announcement", "confidence": 0.85,
                        }]
                    }
                return {
                    "results": [{
                        "id": 1, "same_company": True, "is_event": True,
                        "type": "expansion", "date": "2026-12-22",
                        "quote": "opens a new factory", "confidence": 0.94,
                    }]
                }

            with patch.object(llm, "available", return_value=True), \
                 patch.object(llm, "ask_json", side_effect=fake_comp_llm):
                save_comp = run(col_comp.handle_company({"key": str(cid_1)}, tx_svc))
            assert save_comp is not None
            save_comp(conn)
            check(
                llm_urls_batched == [
                    ["https://www.alphapack-test.eg/news/disclosure"],
                    ["https://dailynewsegypt.com/alphapack-second-factory"],
                ],
                f"P0-7: Stage 1 dedup skips DB URL and site-probed URL during SearXNG fallback ({llm_urls_batched})",
            )

            # P1-6: on_failed handlers wired & record cooldown / failure count
            give_up_company(conn, {"key": str(cid_2)}, "RuntimeError('boom')")
            chk_row = conn.execute("SELECT found FROM analytics.signal_checks WHERE company_key = %s", (sentinel_key_2,)).fetchone()
            check(chk_row is not None and chk_row["found"] == 0, "P1-6: give_up_company records found=0 cooldown in analytics.signal_checks")

            conn.execute("UPDATE analytics.signal_feed_state SET consecutive_failures = 0 WHERE feed_name = %s", (sentinel_feed,))
            give_up_feed(conn, {"key": sentinel_feed}, "RuntimeError('feed boom')")
            check(load_feed_state(conn, sentinel_feed)["consecutive_failures"] == 1, "P1-6: give_up_feed increments consecutive_failures")

            svc_obj = make_service()
            try:
                check(
                    "signal_company" in svc_obj.on_failed and "signal_feed" in svc_obj.on_failed,
                    "make_service registers on_failed handlers for signal_company and signal_feed",
                )
            finally:
                svc_obj.conn.close()

            # 7. P2-5 & P2-6: Dynamic SIGNALS_TRIAL in top_up() + _watched_ticket_leads ordered by MIN(l.rank)
            conn.execute("DELETE FROM analytics.signal_checks WHERE company_key IN (%s, %s)", (sentinel_key_1, sentinel_key_2))
            uid = conn.execute(
                "INSERT INTO app.users (email, password_hash) VALUES ('zz_phase1_test@jusoor.test', 'x') RETURNING user_id"
            ).fetchone()["user_id"]
            tid = conn.execute(
                """INSERT INTO app.tickets (user_id, status, input, watch_until)
                   VALUES (%s, 'done', '{}'::jsonb, now() + interval '7 days')
                   RETURNING ticket_id""",
                (uid,),
            ).fetchone()["ticket_id"]
            # Give lower company_id (cid_1) worse rank=40, and higher company_id (cid_2) rank=1!
            conn.execute(
                """INSERT INTO app.ticket_leads (ticket_id, company_id, rank, fit_score, first_batch)
                   VALUES (%s, %s, 40, 0.7, true), (%s, %s, 1, 0.95, true)""",
                (tid, cid_1, tid, cid_2),
            )
            watched_order = planner._watched_ticket_leads(conn, 500)
            pos_2 = watched_order.index(cid_2)
            pos_1 = watched_order.index(cid_1)
            check(pos_2 < pos_1, f"P2-6: _watched_ticket_leads orders rank=1 (cid={cid_2}) before rank=40 (cid={cid_1})")

            with patch.dict(os.environ, {"JUSOOR_SIGNALS_APPROVED": "0", "SIGNALS_TRIAL": "0"}, clear=False):
                added_zero = planner.top_up(conn)
            check(added_zero == 0, "P2-5: top_up reads SIGNALS_TRIAL='0' dynamically at call time")

            # Roll back the entire integration transaction so local Postgres stays 100% clean!
            raise psycopg.Rollback()

        # Verify rollback left zero test artifacts
        leftover = conn.execute(
            "SELECT count(*) AS n FROM core.companies WHERE company_key IN (%s, %s)",
            (sentinel_key_1, sentinel_key_2),
        ).fetchone()["n"]
        check(leftover == 0, "rolled-back Postgres integration test left 0 test rows behind")

def test_phase0_regressions() -> None:
    print("\n-- Phase 0 regressions: quote folding, SSRF guard, redirects, WAF 503")
    from agents.scorer import evidence as ev
    from agents.scorer.live_search import signal_check_min_confidence

    check(llm.quoted("\u0625\u0646\u062a\u0627\u062c \u0664\u0660 \u0637\u0646", "\u0625\u0646\u062a\u0627\u062c 40 \u0637\u0646"), "Arabic-Indic digits fold to ASCII in quotes")
    check(llm.quoted("\u06a9\u0648\u0641\u0631\u062a\u06cc\u0646\u0627", "\u0643\u0648\u0641\u0631\u062a\u064a\u0646\u0627"), "Persian kaf/yeh fold to Arabic")
    check(llm.quoted("new fac\u200btory opens", "A new factory opens today"), "zero-width chars stripped from quotes")
    check(not llm.quoted("...", "text ... more"), "punctuation-only quote rejected")
    check(not llm.quoted("new fact", "a new factory"), "partial-word quote rejected (whole-word boundary)")
    check(not llm.quoted("ab", "ab cd"), "quote shorter than min_chars rejected")
    with patch.dict(os.environ, {"SIGNAL_CHECK_MIN_CONFIDENCE": "nan"}):
        check(signal_check_min_confidence() == 0.70, "NaN min-confidence env falls back to default")

    check(not ev._is_public_ip("127.0.0.1") and not ev._is_public_ip("10.0.0.5") and not ev._is_public_ip("169.254.169.254")
          and not ev._is_public_ip("::1") and not ev._is_public_ip("0.0.0.0") and not ev._is_public_ip("224.0.0.1"),
          "SSRF guard blocks loopback/private/link-local/multicast/unspecified")
    check(ev._is_public_ip("8.8.8.8"), "SSRF guard allows public IPs")
    try:
        ev._assert_public_url("http://127.0.0.1/admin")
        check(False, "SSRF guard rejects loopback URL")
    except ev._UnsafeUrl:
        check(True, "SSRF guard rejects loopback URL")
    try:
        ev._assert_public_url("file:///etc/passwd")
        check(False, "SSRF guard rejects non-http scheme")
    except ev._UnsafeUrl:
        check(True, "SSRF guard rejects non-http scheme")

    hops: list[str] = []

    def fake_send(method, url, timeout, ctx, headers):
        hops.append(url)
        return 302, "http://127.0.0.1/secret", ""

    with patch.object(ev, "_send_once", fake_send), patch.object(ev, "_assert_public_url", lambda u: (_ for _ in ()).throw(ev._UnsafeUrl("x")) if "127.0.0.1" in u else None):
        code, _, err = ev._default_http_check("https://news.example-site.org/a")
    check(code == 0 and "ssrf_blocked" in err, "redirect hop to private IP is blocked")

    hops.clear()
    with patch.object(ev, "_send_once", lambda m, u, t, c, h: (302, u + "x", "")), patch.object(ev, "_assert_public_url", lambda u: None):
        code, _, err = ev._default_http_check("https://news.example-site.org/a")
    check(code == 0 and "too_many_redirects" in err, "redirect chain capped at 5 hops")

    with patch.object(ev, "_send_once", lambda m, u, t, c, h: (503, "", "<title>Just a moment...</title> Cloudflare")), patch.object(ev, "_assert_public_url", lambda u: None):
        code, _, err = ev._default_http_check("https://news.example-site.org/a")
    check("bot_challenge" in err, "503 with Cloudflare marker flagged as bot challenge")
    res = run(ev.validate_urls_async(["https://news.example-site.org/a"], fetcher=lambda u: (503, u, "http_503_bot_challenge")))
    check(res["https://news.example-site.org/a"].status == "bot_blocked", "validate_urls_async maps WAF 503 to bot_blocked")

    methods: list[str] = []

    def timeout_head(m, u, t, c, h):
        methods.append(m)
        raise TimeoutError("timed out")

    with patch.object(ev, "_send_once", timeout_head), patch.object(ev, "_assert_public_url", lambda u: None):
        code, _, err = ev._default_http_check("https://news.example-site.org/a")
    check(methods == ["HEAD"] and err.startswith("timeout"), "HEAD timeout does not trigger a second GET timeout")

    seq = iter([(403, "", ""), (404, "", "")])
    with patch.object(ev, "_send_once", lambda m, u, t, c, h: next(seq)), patch.object(ev, "_assert_public_url", lambda u: None):
        code, _, err = ev._default_http_check("https://news.example-site.org/a")
    check(code == 403, "HEAD 403 preserved as bot_blocked when GET fallback fails")

    res = run(ev.validate_urls_async(["https://a.example-site.org/x"], fetcher=lambda u: (200, "http://localhost/x", "")))
    check(res["https://a.example-site.org/x"].status == "dead", "redirect resolving to placeholder/localhost is rejected")

    # Critic Round 2 regressions (P0-1..P0-2, P1-1..P1-5)
    print("\n-- Critic Audit Regressions (SSRF/CGNAT, verifier confidence/stale/Later, AR proclitics, PII scrub, loop client)")
    from agents.scorer.live_search import verify_candidates as ls_verify
    from agents.scorer.schemas import ScorerLeadInput
    import agents.signal_collector.http as sc_http

    # P0-1: CGNAT blocked
    check(not ev._is_public_ip("100.64.0.1"), "SSRF guard blocks CGNAT 100.64.0.0/10 via is_global")

    # P0-1: PoliteFetcher SSRF, 302 to 127.0.0.1, 302 to blocked host, >5 redirect hops
    pf = PoliteFetcher(min_delay=0.0)
    pf._blocked_hosts["blocked-redir.example.org"] = None
    with patch.object(sc_http, "_assert_public_url", side_effect=ev._UnsafeUrl("non_public_address")):
        r_cgnat = pf._raw_http_get("http://100.64.0.1/internal", {}, 2.0)
    check(r_cgnat.outcome == "dead" and "ssrf_blocked" in (r_cgnat.error or ""), "PoliteFetcher blocks CGNAT/private IP")

    class _FakeResp:
        def __init__(self, status: int, headers: dict[str, str], url: str, body: bytes = b""):
            self.status_code = status
            self.headers = headers
            self.url = url
            self.encoding = "utf-8"
            self._body = body
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def iter_bytes(self):
            if self._body:
                yield self._body

    class _FakeClient:
        def __init__(self, handler, *a, **kw):
            self._h = handler
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def stream(self, method, url):
            return self._h(url)

    def _mock_httpx(handler):
        mod = types.ModuleType("httpx2")
        mod.Client = lambda *a, **kw: _FakeClient(handler, *a, **kw)
        return mod

    def _assert_no_loopback(u: str) -> None:
        if "127.0.0.1" in u:
            raise ev._UnsafeUrl("non_public_address")

    with patch.dict(sys.modules, {"httpx2": _mock_httpx(lambda u: _FakeResp(302, {"location": "http://127.0.0.1/secret"}, u))}), \
         patch.object(sc_http, "_assert_public_url", _assert_no_loopback):
        r_ssrf_redir = pf._raw_http_get("https://public.example.org/start", {}, 2.0)
    check(r_ssrf_redir.outcome == "dead" and "ssrf_blocked" in (r_ssrf_redir.error or ""), "PoliteFetcher blocks 302 redirect to 127.0.0.1")

    with patch.dict(sys.modules, {"httpx2": _mock_httpx(lambda u: _FakeResp(302, {"location": "https://blocked-redir.example.org/page"}, u))}), \
         patch.object(sc_http, "_assert_public_url", lambda u: None):
        r_blk_redir = pf._raw_http_get("https://public.example.org/start", {}, 2.0)
    check(r_blk_redir.outcome == "bot_blocked" and r_blk_redir.error == "redirect_to_blocked_site", "PoliteFetcher blocks 302 redirect to _blocked_hosts")

    with patch.dict(sys.modules, {"httpx2": _mock_httpx(lambda u: _FakeResp(302, {"location": u + "x"}, u))}), \
         patch.object(sc_http, "_assert_public_url", lambda u: None):
        r_loop = pf._raw_http_get("https://public.example.org/r", {}, 2.0)
    check(r_loop.outcome == "dead" and r_loop.error == "too_many_redirects", "PoliteFetcher caps redirect chain at 5 hops")

    # P0-2 & P1-3: SignalVerifier confidence validation, short quote, 120d hiring TTL, Later propagation
    sv = SignalVerifier(reference_date=date(2026, 12, 28))
    sv_comp = CompanyTarget(company_id=1, company_key="d:acme.eg|EG", company_name="Acme Packaging", country="EG", domain="acme.eg")
    sv_cand = RawCandidate(
        company=sv_comp, url="https://news.acme.eg/hiring-2026",
        title="Acme Packaging hiring packaging engineers",
        text="Acme Packaging is hiring new packaging engineers in Cairo.",
        source="news.acme.eg", source_kind="feed_news", published_date="2026-12-20",
    )
    bad_confs: list[dict[str, Any]] = [
        {"id": 1, "same_company": True, "is_event": True, "type": "hiring", "date": "2026-12-20", "quote": "hiring new packaging engineers"},  # omitted
        {"id": 1, "same_company": True, "is_event": True, "type": "hiring", "date": "2026-12-20", "quote": "hiring new packaging engineers", "confidence": None},
        {"id": 1, "same_company": True, "is_event": True, "type": "hiring", "date": "2026-12-20", "quote": "hiring new packaging engineers", "confidence": float("nan")},
        {"id": 1, "same_company": True, "is_event": True, "type": "hiring", "date": "2026-12-20", "quote": "hiring new packaging engineers", "confidence": float("inf")},
        {"id": 1, "same_company": True, "is_event": True, "type": "hiring", "date": "2026-12-20", "quote": "hiring new packaging engineers", "confidence": True},
        {"id": 1, "same_company": True, "is_event": True, "type": "hiring", "date": "2026-12-20", "quote": "hiring new packaging engineers", "confidence": "0.9"},
        {"id": 1, "same_company": True, "is_event": True, "type": "hiring", "date": "2026-12-20", "quote": "new", "confidence": 0.92},  # <8 chars
    ]
    for idx_bc, bad_row in enumerate(bad_confs):
        async def _mock_bad(_s, _d, model=None, max_tokens=900, _r=bad_row, **_kw):
            return {"results": [_r]}
        with patch.object(llm, "available", return_value=True), patch.object(llm, "ask_json", side_effect=_mock_bad):
            got_bc, ok_bc = run(sv.verify_company_batch(sv_comp, [sv_cand]))
        check(ok_bc and got_bc == [], f"SignalVerifier rejects invalid row #{idx_bc}")

    stale_hiring_cand = RawCandidate(
        company=sv_comp, url="https://news.acme.eg/old-hiring",
        title="Acme Packaging hiring packaging engineers",
        text="Acme Packaging is hiring new packaging engineers in Cairo.",
        source="news.acme.eg", source_kind="feed_news", published_date="2026-08-20",  # >120d old
    )
    async def _mock_invented_date(_s, _d, model=None, max_tokens=900, **_kw):
        return {"results": [{"id": 1, "same_company": True, "is_event": True, "type": "hiring", "date": "2026-12-27", "quote": "hiring new packaging engineers", "confidence": 0.95}]}
    with patch.object(llm, "available", return_value=True), patch.object(llm, "ask_json", side_effect=_mock_invented_date):
        got_sh, ok_sh = run(sv.verify_company_batch(sv_comp, [stale_hiring_cand]))
    check(ok_sh and got_sh == [], "SignalVerifier rejects 120d-old hiring candidate even if LLM invents yesterday's date")

    async def _raise_later(_s, _d, model=None, max_tokens=900, **_kw):
        raise Later("rate limited", seconds=30)
    try:
        with patch.object(llm, "available", return_value=True), patch.object(llm, "ask_json", side_effect=_raise_later):
            run(sv.verify_company_batch(sv_comp, [sv_cand]))
        check(False, "SignalVerifier re-raises Later")
    except Later:
        check(True, "SignalVerifier re-raises Later")

    # P1-1: Arabic proclitic false positive rejected
    proclitic_matcher = EntityMatcher([
        CompanyTarget(company_id=9, company_key="d:sina-pack.eg|EG", company_name="Sina Pack", country="EG", company_name_ar="شركة سينا للصناعات والتغليف"),
    ])
    check(
        proclitic_matcher.match("أعلنت شركة النصر للصناعات والتغليف عن توسع مصنعها في مصر") is None,
        "EntityMatcher rejects Arabic proclitic false positive (للصناعات/والتغليف)",
    )

    # P1-2: live_search.verify_candidates scrubs PII from claim & snippet
    pii_lead = ScorerLeadInput(company_id="c_pii", company_name="Acme Pack", country="EG", domain="acmepack.eg")
    pii_cand = {
        "url": "https://news.acmepack.eg/plant",
        "title": "Acme Pack new factory",
        "text": "Acme Pack opens new plant contact sales@acmepack.eg or +20 100 123 4567 today.",
        "combined": "Acme Pack new factory Acme Pack opens new plant contact sales@acmepack.eg or +20 100 123 4567 today.",
        "published_date": "2026-12-20",
    }
    async def _mock_pii(_s, _d, model=None, max_tokens=900, **_kw):
        return {"results": [{"id": 1, "same_company": True, "is_event": True, "type": "expansion", "date": "2026-12-20",
                             "quote": "opens new plant contact sales@acmepack.eg or +20 100 123 4567", "confidence": 0.92}]}
    with patch.object(llm, "available", return_value=True), patch.object(llm, "ask_json", side_effect=_mock_pii):
        got_pii, ok_pii = run(ls_verify(pii_lead, [pii_cand], reference_date=date(2026, 12, 28)))
    check(
        ok_pii and len(got_pii) == 1
        and "sales@acmepack.eg" not in got_pii[0].claim and "+20 100 123 4567" not in got_pii[0].claim
        and "sales@acmepack.eg" not in got_pii[0].snippet and "+20 100 123 4567" not in got_pii[0].snippet,
        "live_search.verify_candidates scrubs email/phone PII from claim & snippet",
    )

    # P1-4: validate_urls_async rejects http->https or 404->homepage fallback resolving to localhost
    def _https_to_localhost(u: str):
        if u.startswith("https://"):
            return 200, "http://localhost/home", ""
        return 404, u, "http_404"
    res_https_loc = run(ev.validate_urls_async(["http://old.example-site.org/page"], fetcher=_https_to_localhost))
    check(res_https_loc["http://old.example-site.org/page"].status == "dead", "validate_urls_async rejects http->https resolving to localhost")

    def _home_to_localhost(u: str):
        if u.endswith("/missing"):
            return 404, u, "http_404"
        return 200, "http://localhost/", ""
    res_home_loc = run(ev.validate_urls_async(["https://ok.example-site.org/missing"], fetcher=_home_to_localhost))
    check(res_home_loc["https://ok.example-site.org/missing"].status == "dead", "validate_urls_async rejects 404->homepage resolving to localhost")

    # P1-5: shared.llm._client_for returns distinct clients across sequential asyncio.run() loops
    async def _get_cli():
        return llm._client_for("test-key", "https://example.invalid/v1")
    c1 = asyncio.run(_get_cli())
    c2 = asyncio.run(_get_cli())
    check(c1 is not c2, "shared.llm._client_for creates distinct AsyncOpenAI client per event loop")

def test_phase2_connectors() -> None:
    print("\n-- Phase 2 connectors: jobs, tenders, exhibitions, regulation, service dispatch")
    from agents.signal_collector.connectors.exhibitions import match_exhibitors, parse_exhibitors_page
    from agents.signal_collector.connectors.jobs import (
        JobPosting,
        aggregate_job_bursts,
        extract_job_postings_jsonld,
        is_b2b_industrial_role,
        parse_jobs_feed,
    )
    from agents.signal_collector.connectors.regulation import match_regulation_notices, parse_regulation_feed
    from agents.signal_collector.connectors.tenders import (
        classify_tender_role,
        extract_tender_deadline,
        match_tenders,
        parse_tenders_feed,
    )

    ref = date(2026, 12, 28)
    comps = [
        CompanyTarget(company_id=10, company_key="d:juhayna.com|EG", company_name="Juhayna Food Industries", country="EG", domain="juhayna.com", website="https://www.juhayna.com"),
        CompanyTarget(company_id=11, company_key="d:almarai.com|SA", company_name="Almarai", country="SA", domain="almarai.com", website="https://www.almarai.com"),
        CompanyTarget(company_id=12, company_key="d:sadafco.com|SA", company_name="SADAFCO", country="SA", domain="sadafco.com", website="https://www.sadafco.com"),
    ]
    matcher = EntityMatcher(comps)

    # 1. Jobs: B2B vs retail filter (EN + AR)
    check(is_b2b_industrial_role("Senior Packaging Engineer"), "jobs filter keeps Packaging Engineer")
    check(is_b2b_industrial_role("Plant Manager - Dairy Line"), "jobs filter keeps Plant Manager")
    check(is_b2b_industrial_role("مدير مشتريات وسلاسل إمداد"), "jobs filter keeps Arabic procurement manager")
    check(is_b2b_industrial_role("مهندس تغليف وجودة"), "jobs filter keeps Arabic packaging engineer")
    check(not is_b2b_industrial_role("Cashier - Maadi Branch"), "jobs filter drops Cashier")
    check(not is_b2b_industrial_role("Barista / Waiter"), "jobs filter drops Barista/Waiter")
    check(not is_b2b_industrial_role("Delivery Driver"), "jobs filter drops Delivery Driver")
    check(not is_b2b_industrial_role("كاشير فرع الجيزة"), "jobs filter drops Arabic cashier")
    check(not is_b2b_industrial_role("مندوب مبيعات تجزئة وسائق"), "jobs filter drops Arabic retail/driver")

    # JSON-LD single + @graph + PII stripping
    careers_html = """<html><head>
    <script type="application/ld+json">
    {"@context":"https://schema.org","@type":"JobPosting",
     "title":"Plant Manager",
     "url":"https://www.juhayna.com/careers/plant-manager",
     "datePosted":"2026-12-20",
     "hiringOrganization":{"@type":"Organization","name":"Juhayna Food Industries","sameAs":"https://www.juhayna.com"},
     "hiringManager":{"name":"John Doe Secret","email":"john.doe@juhayna.com"},
     "contactPoint":{"telephone":"+20 100 555 0199"},
     "description":"Lead dairy production. Contact hr@juhayna.com or https://www.linkedin.com/in/recruiter-jane"}
    </script>
    <script type="application/ld+json">
    {"@context":"https://schema.org","@graph":[
      {"@type":"JobPosting","title":"Packaging Engineer","url":"/careers/pkg-eng","datePosted":"2026-12-18",
       "hiringOrganization":{"@type":"Organization","name":"Juhayna Food Industries","sameAs":"https://www.juhayna.com"}},
      {"@type":"JobPosting","title":"Procurement Specialist","url":"/careers/proc","datePosted":"2026-12-15",
       "hiringOrganization":{"@type":"Organization","name":"Juhayna Food Industries","sameAs":"https://www.juhayna.com"}},
      {"@type":"JobPosting","title":"Quality Assurance Manager","url":"/careers/qa","datePosted":"2026-12-12",
       "hiringOrganization":{"@type":"Organization","name":"Juhayna Food Industries","sameAs":"https://www.juhayna.com"}},
      {"@type":"JobPosting","title":"Cashier","url":"/careers/cashier","datePosted":"2026-12-22",
       "hiringOrganization":{"@type":"Organization","name":"Juhayna Food Industries","sameAs":"https://www.juhayna.com"}},
      {"@type":"JobPosting","title":"Maintenance Engineer","url":"/careers/old-maint","datePosted":"2026-08-01",
       "hiringOrganization":{"@type":"Organization","name":"Juhayna Food Industries","sameAs":"https://www.juhayna.com"}}
    ]}
    </script></head><body></body></html>"""
    parsed_jobs = extract_job_postings_jsonld(careers_html, "https://www.juhayna.com/careers")
    check(len(parsed_jobs) == 6, f"extract_job_postings_jsonld parses single + @graph ({len(parsed_jobs)})")
    all_job_text = " ".join(f"{j.title} {j.summary}" for j in parsed_jobs)
    check("John Doe" not in all_job_text and "hr@juhayna.com" not in all_job_text
          and "+20 100 555 0199" not in all_job_text and "linkedin.com/in/" not in all_job_text,
          "JSON-LD strips hiringManager/contact/email/phone/LinkedIn /in/ PII")

    bursts = aggregate_job_bursts(parsed_jobs, matcher, source="wuzzuf", reference_date=ref)
    check(len(bursts) == 1 and bursts[0].source_kind == "feed_jobs" and bursts[0].role_hint == "employer",
          "aggregate_job_bursts collapses 4 recent B2B roles into 1 RawCandidate")
    check("Hiring 4 industrial/procurement roles" in bursts[0].title
          and "Cashier" not in bursts[0].title and "Maintenance Engineer" not in bursts[0].title,
          "burst drops Cashier noise and >90d old Maintenance Engineer")

    # Job board RSS strips /in/ LinkedIn links
    jobs_rss = """<rss version="2.0"><channel>
      <item><title>Almarai - Supply Chain Manager</title>
      <link>https://www.bayt.com/en/job/123</link>
      <description>Join Almarai in Riyadh. Apply via https://linkedin.com/in/hr-person</description>
      <pubDate>Mon, 21 Dec 2026 10:00:00 GMT</pubDate></item>
    </channel></rss>"""
    j_rss_posts = parse_jobs_feed(jobs_rss, "https://www.bayt.com/en/rss/jobs/")
    check(len(j_rss_posts) == 1 and "linkedin.com/in/" not in j_rss_posts[0].summary,
          "parse_jobs_feed parses RSS and strips employee LinkedIn /in/ URL")

    # /careers JSON-LD wired into probe_company_site
    def _mock_careers_transport(url: str, headers: dict[str, str], timeout: float) -> FetchResult:
        if url.endswith("/careers"):
            return FetchResult(url=url, final_url=url, status=200, outcome="ok", text=careers_html)
        return FetchResult(url=url, final_url=url, status=404, outcome="dead")

    pf_site = PoliteFetcher(min_delay=0.0, transport=_mock_careers_transport)
    probed = run(probe_company_site(comps[0], pf_site, paths=("/careers",)))
    check(len(probed) == 1 and probed[0].default_signal_type == "hiring" and "Hiring 4" in probed[0].title,
          "probe_company_site extracts B2B JSON-LD burst from /careers")

    # 2. Tenders: buyer vs winner (EN + AR), deadline extraction, expired dropped, portal host skipped
    check(classify_tender_role("Almarai issues tender RFQ-2026-99 for milk cartons") == "buyer", "tender role buyer EN")
    check(classify_tender_role("SADAFCO wins tender worth SAR 40M") == "winner", "tender role winner EN")
    check(classify_tender_role("طرح مناقصة عامة لتوريد عبوات") == "buyer", "tender role buyer AR")
    check(classify_tender_role("فازت بمناقصة توريد الألبان") == "winner", "tender role winner AR")
    check(extract_tender_deadline("Closing date: 2027-02-15") == date(2027, 2, 15), "tender deadline ISO parsed")
    check(extract_tender_deadline("آخر موعد: 20/01/2027") == date(2027, 1, 20), "tender deadline AR DD/MM/YYYY parsed")

    tenders_rss = """<rss version="2.0"><channel>
      <item><title>Almarai issues tender RFQ-2026-44 for packaging lines</title>
      <link>https://tenders.etimad.sa/tender/44</link>
      <description>Public tender closing date: 2027-02-10</description>
      <pubDate>Mon, 21 Dec 2026 08:00:00 GMT</pubDate></item>
      <item><title>SADAFCO wins tender for cold chain logistics</title>
      <link>https://tenders.etimad.sa/tender/45</link>
      <description>Awarded contract for Dammam hub.</description>
      <pubDate>Tue, 22 Dec 2026 08:00:00 GMT</pubDate></item>
      <item><title>Almarai expired tender for cartons</title>
      <link>https://tenders.etimad.sa/tender/old</link>
      <description>Deadline: 2026-10-01</description>
      <pubDate>Tue, 01 Sep 2026 08:00:00 GMT</pubDate></item>
    </channel></rss>"""
    parsed_tenders = parse_tenders_feed(tenders_rss, "https://tenders.etimad.sa/rss", reference_date=ref)
    check(len(parsed_tenders) == 2, f"parse_tenders_feed drops expired tender ({len(parsed_tenders)})")
    matched_tenders = match_tenders(parsed_tenders, matcher, source="etimad", country_hint="SA", feed_url="https://tenders.etimad.sa/rss", reference_date=ref)
    by_role = {c.company.company_key: c for c in matched_tenders}
    check(
        len(matched_tenders) == 2
        and by_role["d:almarai.com|SA"].role_hint == "buyer"
        and by_role["d:almarai.com|SA"].expires_at == "2027-02-10"
        and by_role["d:sadafco.com|SA"].role_hint == "winner"
        and by_role["d:sadafco.com|SA"].source_kind == "feed_tender",
        "match_tenders sets buyer/winner, expires_at, feed_tender",
    )

    # 3. Exhibitions: official domain reverse-matching + skip event host
    ex_html = """<html><body>
      <div class="exhibitor-card">
        <h3>SADAFCO Dairy</h3>
        <a href="https://www.gulfood.com/exhibitors/sadafco">View Profile</a>
        <a href="https://www.sadafco.com">Website</a>
      </div>
      <div class="exhibitor-card">
        <h3>Unknown Small Booth</h3>
        <a href="https://www.gulfood.com/exhibitors/unknown">View Profile</a>
      </div>
    </body></html>"""
    ex_entries = parse_exhibitors_page(ex_html, "https://www.gulfood.com/exhibitors", event_name="Gulfood 2027", event_date="2027-01-26")
    ex_cands = match_exhibitors(ex_entries, matcher, source="gulfood_exhibitors", event_name="Gulfood 2027", feed_url="https://www.gulfood.com/exhibitors")
    check(
        len(ex_cands) == 1
        and ex_cands[0].company.company_key == "d:sadafco.com|SA"
        and ex_cands[0].source_kind == "feed_exhibition"
        and ex_cands[0].default_signal_type == "trade_show",
        "exhibitions matches official website domain and skips event host",
    )

    # 4. Regulation: SFDA notice matching + skip regulator host
    reg_rss = """<rss version="2.0"><channel>
      <item><title>SFDA approves Almarai new sterile dairy facility</title>
      <link>https://www.sfda.gov.sa/en/news/almarai-2026</link>
      <description>Regulatory approval granted by SFDA.</description>
      <pubDate>Wed, 16 Dec 2026 09:00:00 GMT</pubDate></item>
    </channel></rss>"""
    reg_notices = parse_regulation_feed(reg_rss, "https://www.sfda.gov.sa/en/news")
    reg_cands = match_regulation_notices(reg_notices, matcher, source="sfda_sa_news", regulator_name="SFDA", country_hint="SA", feed_url="https://www.sfda.gov.sa/en/news")
    check(
        len(reg_cands) == 1
        and reg_cands[0].company.company_key == "d:almarai.com|SA"
        and reg_cands[0].source_kind == "feed_regulation"
        and reg_cands[0].role_hint == "issuer",
        "regulation matches SFDA notice with source_kind=feed_regulation and role=issuer",
    )

    # 5. Service dispatcher routes all 5 kinds + work.limits buckets
    sc = SignalCollector(fetcher=PoliteFetcher(min_delay=0.0))
    check(sc._limit_for_feed_kind("jobs") == "jobs:fetch", "jobs uses jobs:fetch limit bucket")
    check(sc._limit_for_feed_kind("tenders") == "tenders:fetch", "tenders uses tenders:fetch limit bucket")
    check(sc._limit_for_feed_kind("rss_news") == "feed:fetch", "rss_news uses feed:fetch limit bucket")
    check(sc._limit_for_feed_kind("exhibitions") == "feed:fetch", "exhibitions uses feed:fetch limit bucket")
    check(sc._limit_for_feed_kind("regulation") == "feed:fetch", "regulation uses feed:fetch limit bucket")

    d_jobs = sc._dispatch_feed("jobs", jobs_rss, {"name": "bayt_jobs", "country": "SA"}, matcher, "https://www.bayt.com/en/rss/jobs/")
    d_tend = sc._dispatch_feed("tenders", tenders_rss, {"name": "etimad", "country": "SA"}, matcher, "https://tenders.etimad.sa/rss")
    d_exh = sc._dispatch_feed("exhibitions", ex_html, {"name": "gulfood", "event_name": "Gulfood 2027", "country": "AE"}, matcher, "https://www.gulfood.com/exhibitors")
    d_reg = sc._dispatch_feed("regulation", reg_rss, {"name": "sfda", "regulator_name": "SFDA", "country": "SA"}, matcher, "https://www.sfda.gov.sa/en/news")
    check(
        len(d_jobs) == 1 and d_jobs[0].source_kind == "feed_jobs"
        and len(d_tend) == 2 and all(c.source_kind == "feed_tender" for c in d_tend)
        and len(d_exh) == 1 and d_exh[0].source_kind == "feed_exhibition"
        and len(d_reg) == 1 and d_reg[0].source_kind == "feed_regulation",
        "_dispatch_feed routes jobs/tenders/exhibitions/regulation to correct connectors and source_kind",
    )

    # --- Phase 2 Critic Blueprint Regressions (#21: P0-1..P0-2, P1-1..P1-4) ---
    # 1. P0-1: whole-word matching stops 'iso' in 'supervisor'/'advisor' and keeps Arabic food-safety officer
    for bad_role in ("Retail Store Supervisor", "Sales Advisor", "Beauty Advisor", "Shift Supervisor", "فرد أمن"):
        check(not is_b2b_industrial_role(bad_role), f"is_b2b_industrial_role rejects '{bad_role}'")
    for good_role in ("ISO 9001 Quality Lead", "مسؤول سلامة وأمن غذائي"):
        check(is_b2b_industrial_role(good_role), f"is_b2b_industrial_role keeps '{good_role}'")

    # 2. P1-2/P1-3: sameAs list skips linkedin.com, /in/ job URL falls back, bare www.linkedin.com/in/ stripped, relative HTML link resolved
    edge_jsonld = """<script type="application/ld+json">
    {"@context":"https://schema.org","@type":"JobPosting",
     "title":"Procurement Manager",
     "url":"https://linkedin.com/in/recruiter-x",
     "datePosted":"2026-12-20",
     "hiringOrganization":{"@type":"Organization","name":"Juhayna","sameAs":["https://www.linkedin.com/company/juhayna","https://www.juhayna.com"]},
     "description":"Apply directly. Recruiter www.linkedin.com/in/jane-doe"}
    </script>"""
    edge_posts = extract_job_postings_jsonld(edge_jsonld, "https://www.juhayna.com/careers")
    check(
        len(edge_posts) == 1
        and edge_posts[0].company_domain == "juhayna.com"
        and edge_posts[0].url == "https://www.juhayna.com/careers"
        and "linkedin.com/in/" not in edge_posts[0].summary,
        "jobs.py JSON-LD picks non-social sameAs domain, sanitizes /in/ url, strips bare www.linkedin.com/in/",
    )
    rel_html = '<html><body><a href="/careers/job-1">Senior Packaging Engineer</a></body></html>'
    rel_posts = parse_jobs_feed(rel_html, "https://www.juhayna.com/careers")
    check(
        len(rel_posts) == 1 and rel_posts[0].url == "https://www.juhayna.com/careers/job-1",
        "jobs.py resolves relative /careers/job-1 link in HTML board",
    )

    # 3. P0-2 & P1-2: nested <div> exhibitor card + relative href + upcoming Gulfood 2027 event_date passes SignalVerifier
    nested_ex_html = """<html><body>
      <div class="exhibitor-card">
        <div class="logo"><img src="/img/sadafco.png"/></div>
        <h3>SADAFCO</h3>
        <a href="/exhibitors/sadafco">Profile</a>
        <a href="https://www.sadafco.com">Website</a>
      </div>
    </body></html>"""
    nested_entries = parse_exhibitors_page(
        nested_ex_html, "https://www.gulfood.com/exhibitors",
        event_name="Gulfood 2027", event_date="2027-01-26",
    )
    nested_cands = match_exhibitors(
        nested_entries, matcher, source="gulfood", event_name="Gulfood 2027",
        feed_url="https://www.gulfood.com/exhibitors", reference_date=ref,
    )
    check(
        len(nested_cands) == 1
        and nested_cands[0].url == "https://www.gulfood.com/exhibitors/sadafco"
        and nested_cands[0].expires_at == "2027-01-26",
        "exhibitions.py parses nested <div> + relative href and sets expires_at for upcoming show",
    )
    sv_ex = SignalVerifier(reference_date=ref)
    pre_ex = sv_ex.prefilter(nested_cands)
    check(len(pre_ex) == 1, "SignalVerifier.prefilter keeps upcoming trade_show event_date (+29d)")

    async def _mock_ex_llm(_s, _d, model=None, max_tokens=900, **_kw):
        return {"results": [{"id": 1, "same_company": True, "is_event": True, "type": "trade_show",
                             "date": "2027-01-26", "quote": "SADAFCO exhibits at Gulfood 2027", "confidence": 0.92}]}

    with patch.object(llm, "available", return_value=True), patch.object(llm, "ask_json", side_effect=_mock_ex_llm):
        ver_ex, ok_ex = run(sv_ex.verify_company_batch(comps[2], nested_cands))
    check(ok_ex and len(ver_ex) == 1 and ver_ex[0].expires_at == date(2027, 1, 26),
          "SignalVerifier.verify_company_batch accepts upcoming trade_show with expires_at=2027-01-26")

    # 4. P1-4 & P0-1: Arabic-Indic & British tender deadlines + whole-word 'rfq'
    check(extract_tender_deadline("آخر موعد: ٢٠/٠١/٢٠٢٧") == date(2027, 1, 20), "tenders.py parses Arabic-Indic DD/MM/YYYY deadline")
    check(extract_tender_deadline("Closing date: 15 February 2027") == date(2027, 2, 15), "tenders.py parses British DD Month YYYY deadline")
    check(parse_tenders_feed('<a href="/x">Barfqxyz unrelated notice here</a>', "https://portal.example/") == [],
          "tenders.py whole-word match rejects substring 'rfq' inside unrelated word")

    # 5. P1-1: End-to-end handle_feed invokes jobs:fetch / tenders:fetch limit buckets and respects reference_date
    for f_kind, f_bucket, f_xml in (
        ("jobs", "jobs:fetch", jobs_rss),
        ("tenders", "tenders:fetch", tenders_rss),
    ):
        turns_seen_hf: list[str] = []

        class _FakeSvc:
            async def db(self, fn, *args):
                if fn is load_feed_state:
                    return {"feed_name": f"test_{f_kind}", "kind": f_kind, "url": f"https://{f_kind}.example/rss",
                            "enabled": True, "etag": None, "last_modified": None}
                if fn is load_existing_signal_keys:
                    return []
                return fn(*args)

            async def turn(self, bucket: str) -> None:
                turns_seen_hf.append(bucket)

        pf_hf = PoliteFetcher(min_delay=0.0, transport=lambda u, h, t, _x=f_xml: FetchResult(url=u, final_url=u, status=200, outcome="ok", text=_x))
        sc_hf = SignalCollector(fetcher=pf_hf, reference_date=ref)
        sc_hf._matcher_cache = (float("inf"), matcher)
        with patch.object(llm, "available", return_value=True), \
             patch.object(llm, "ask_json", return_value={"results": []}):
            run(sc_hf.handle_feed({"key": f"test_{f_kind}"}, _FakeSvc()))
        check(turns_seen_hf and turns_seen_hf[0] == f_bucket, f"handle_feed invokes service.turn('{f_bucket}') for kind={f_kind} ({turns_seen_hf})")


def test_phase3_refresh_decouple_report() -> None:
    print("\n-- Phase 3: refresh_leads_for_company, auto-refresh trigger, scorer decoupling, KPI report & calibration")
    from datetime import timedelta
    from agents.scorer import service as scorer_svc
    from agents.scorer.schemas import LeadOutcome
    from agents.signal_collector import report as sc_report
    from agents.signal_collector.verifier import VerifiedSignal
    from shared import tickets

    ref = date(2026, 12, 28)

    # 1. Offline WeightCalibrator integration (refusal < min_outcomes + calibration >= min_outcomes)
    few = [
        LeadOutcome(company_id=f"c{i}", sector="packaging", outcome="deal" if i % 2 == 0 else "not_interested",
                    feature_vector={"product_fit": 30.0, "timing": 20.0 if i % 2 == 0 else 2.0, "size": 10.0, "reachability": 10.0, "confidence": 5.0})
        for i in range(5)
    ]
    res_refused = sc_report.calibrate_from_outcomes(few, sector="packaging", min_outcomes=20)
    check(res_refused["calibrated"] is False and "insufficient_outcomes" in res_refused["reason"],
          "calibrate_from_outcomes refuses cleanly when < min_outcomes")

    enough = [
        LeadOutcome(company_id=f"c{i}", sector="packaging", outcome="deal" if i % 2 == 0 else "not_interested",
                    feature_vector={"product_fit": 30.0 if i % 2 == 0 else 15.0, "timing": 24.0 if i % 2 == 0 else 2.0, "size": 10.0, "reachability": 12.0, "confidence": 7.0})
        for i in range(24)
    ]
    res_cal = sc_report.calibrate_from_outcomes(enough, sector="packaging", min_outcomes=20)
    check(
        res_cal["calibrated"] is True
        and res_cal["samples_used"] == 24
        and abs(sum(res_cal["weights_after"].values()) - 100.0) < 0.05,
        "calibrate_from_outcomes fits L2 weights summing to 100.0 when enough outcomes provided",
    )

    # 2. Scorer decoupling: SIGNAL_LEADS=0 with pre-populated signals hits Hot (75+) with ZERO SearXNG calls;
    #    SIGNAL_LIVE_FALLBACK=1 runs live search ONLY when fact_signal is empty.
    fake_profile = {
        "company_name": "NatPack",
        "business_model": "manufacturer",
        "primary_domain": "packaging",
        "target_industries": ["food manufacturing", "dairy", "beverage"],
        "target_countries": ["EG"],
        "offerings": [
            {"name": "PET bottles", "kind": "product", "category": "packaging", "description": "PET bottles for dairy and beverage bottling factories", "keywords": ["pet", "bottles", "beverage", "dairy", "bottling"]},
            {"name": "HDPE containers", "kind": "product", "category": "packaging", "description": "HDPE containers for dairy and food manufacturing", "keywords": ["hdpe", "dairy", "containers", "food"]},
            {"name": "plastic packaging", "kind": "product", "category": "packaging", "description": "Plastic packaging supply for food and beverage factories", "keywords": ["food", "packaging", "plastic", "factory"]},
        ],
        "confidence": 0.9,
    }
    fake_company = {
        "company_id": 99901,
        "company_key": "d:hotfood.eg|EG",
        "company_name": "HotFood Egypt",
        "country": "EG",
        "city": "Cairo",
        "industry": "Food & Beverage Manufacturing",
        "description": "Large dairy, milk, and juice beverage manufacturing factory in Cairo operating high-speed bottling lines.",
        "website": "https://www.hotfood.eg",
        "domain": "hotfood.eg",
        "email": "info@hotfood.eg",
        "phone": "+20 2 2222 3333",
        "address": "6th of October, Cairo, Egypt",
        "head_count": "250",
    }
    fake_lead = {
        "lead_id": 88801,
        "ticket_id": 77701,
        "company_id": 99901,
        "rank": 1,
        "state": "to_score",
        "status": "done",
        "profile": fake_profile,
        "lead_tier": "gold",
        "estimated_scale": "mid_enterprise",
        "promoted_from_silver": False,
        "need_score": 58,
        "band": "warm",
    }
    fresh_signals = [
        {
            "signal_id": 101,
            "signal_type": "expansion",
            "evidence": "HotFood Egypt opens a new bottling factory in Cairo",
            "evidence_url": "https://www.hotfood.eg/news/new-factory",
            "source": "hotfood.eg",
            "published_date": ref - timedelta(days=10),
        },
        {
            "signal_id": 102,
            "signal_type": "tender",
            "evidence": "HotFood Egypt issues tender RFQ for PET packaging supply",
            "evidence_url": "https://www.hotfood.eg/tenders/pet-2026",
            "source": "hotfood.eg",
            "published_date": ref - timedelta(days=5),
        },
    ]
    searx_calls = 0

    def _count_searx(_q: str):
        nonlocal searx_calls
        searx_calls += 1
        return []

    class _FakeScorerSvc:
        async def db(self, fn, *args):
            if fn is scorer_svc.load:
                return fake_lead, fake_company, ["https://www.hotfood.eg"], fresh_signals
            if fn is scorer_svc.recently_checked:
                return False
            if fn is scorer_svc.load_signals:
                return fresh_signals
            return fn(*args)

        async def turn(self, _limit: str) -> None:
            return None

    orig_sl, orig_fb = scorer_svc.SIGNAL_LEADS, scorer_svc.SIGNAL_LIVE_FALLBACK
    orig_avail = llm.available
    try:
        scorer_svc.SIGNAL_LEADS = 0
        scorer_svc.SIGNAL_LIVE_FALLBACK = False
        llm.available = lambda: False
        sc_obj = scorer_svc.Scorer(search_fetcher=_count_searx, reference_date=ref)
        score_res = run(sc_obj.score(fake_lead, fake_company, ["https://www.hotfood.eg"], fresh_signals))
        check(
            score_res is not None and score_res.need_score >= 75 and score_res.band == "hot",
            f"pre-populated fact_signal drives Hot (75+) score offline (score={getattr(score_res, 'need_score', None)}, band={getattr(score_res, 'band', None)})",
        )
        run(sc_obj.handle({"key": "88801"}, _FakeScorerSvc()))
        check(searx_calls == 0, "SIGNAL_LEADS=0 skips inline SearXNG search completely")

        # SIGNAL_LIVE_FALLBACK=1 skips search when signals exist, runs when empty
        scorer_svc.SIGNAL_LIVE_FALLBACK = True
        llm.available = lambda: True
        with patch.object(scorer_svc, "search_company_signals", return_value=([], False)) as mock_live:
            run(sc_obj.handle({"key": "88801"}, _FakeScorerSvc()))
            check(mock_live.call_count == 0, "SIGNAL_LIVE_FALLBACK=1 does NOT search when fact_signal already populated")

        class _EmptySigSvc(_FakeScorerSvc):
            async def db(self, fn, *args):
                if fn is scorer_svc.load:
                    return fake_lead, fake_company, ["https://www.hotfood.eg"], []
                return await super().db(fn, *args)

        with patch.object(scorer_svc, "search_company_signals", return_value=([], False)) as mock_live_empty:
            run(sc_obj.handle({"key": "88801"}, _EmptySigSvc()))
            check(mock_live_empty.call_count == 1, "SIGNAL_LIVE_FALLBACK=1 triggers live search when fact_signal is empty")
    finally:
        scorer_svc.SIGNAL_LEADS, scorer_svc.SIGNAL_LIVE_FALLBACK = orig_sl, orig_fb
        llm.available = orig_avail

    # 3. Live Postgres checks (rolled back!): refresh_leads_for_company, auto-refresh on high-intent only,
    #    expired signal filtered by load_signals, and read-only build_kpi_report smoke check.
    with connect() as conn:
        kpi = sc_report.build_kpi_report(conn, audit_sample=5)
        for key in ("signals_by_type", "signals_by_source_kind", "gold_b2b_coverage", "hot_lead_tickets", "feed_health", "audit_sample"):
            check(key in kpi, f"build_kpi_report includes '{key}'")
        text_kpi = sc_report.format_report_text(kpi)
        check("Gold B2B coverage" in text_kpi and "Feed health" in text_kpi, "format_report_text renders summary cleanly")

        with conn.transaction():
            ck = "d:zz-phase3-refresh.eg|EG"
            cid = conn.execute(
                """INSERT INTO core.companies (company_key, normalized_name, company_name, country, city, domain, website, outreach_readiness, data_level)
                   VALUES (%s, 'zz phase3 refresh co', 'ZZ Phase3 Refresh Co', 'EG', 'Cairo', 'zz-phase3-refresh.eg', 'https://zz-phase3-refresh.eg', 'high', 'gold')
                   RETURNING company_id""",
                (ck,),
            ).fetchone()["company_id"]
            uid = conn.execute(
                "INSERT INTO app.users (email, password_hash) VALUES ('zz_phase3@jusoor.test', 'x') RETURNING user_id"
            ).fetchone()["user_id"]
            t_active = conn.execute(
                "INSERT INTO app.tickets (user_id, status, input, watch_until) VALUES (%s, 'done', '{}'::jsonb, now() + interval '30 days') RETURNING ticket_id",
                (uid,),
            ).fetchone()["ticket_id"]
            t_cancelled = conn.execute(
                "INSERT INTO app.tickets (user_id, status, input, watch_until) VALUES (%s, 'cancelled', '{}'::jsonb, now() + interval '30 days') RETURNING ticket_id",
                (uid,),
            ).fetchone()["ticket_id"]
            t_expired = conn.execute(
                "INSERT INTO app.tickets (user_id, status, input, watch_until) VALUES (%s, 'done', '{}'::jsonb, now() - interval '1 day') RETURNING ticket_id",
                (uid,),
            ).fetchone()["ticket_id"]
            l_active = conn.execute(
                """INSERT INTO app.ticket_leads (ticket_id, company_id, rank, fit_score, state, need_score, band, first_batch)
                   VALUES (%s, %s, 5, 0.9, 'scored', 60, 'warm', true) RETURNING lead_id""",
                (t_active, cid),
            ).fetchone()["lead_id"]
            l_cancelled = conn.execute(
                """INSERT INTO app.ticket_leads (ticket_id, company_id, rank, fit_score, state, need_score, band, first_batch)
                   VALUES (%s, %s, 5, 0.9, 'scored', 60, 'warm', true) RETURNING lead_id""",
                (t_cancelled, cid),
            ).fetchone()["lead_id"]
            l_expired = conn.execute(
                """INSERT INTO app.ticket_leads (ticket_id, company_id, rank, fit_score, state, need_score, band, first_batch)
                   VALUES (%s, %s, 5, 0.9, 'scored', 60, 'warm', true) RETURNING lead_id""",
                (t_expired, cid),
            ).fetchone()["lead_id"]

            # Low-intent 'news' must NOT trigger refresh
            hi_count = tickets.refresh_leads_for_company
            news_sig = VerifiedSignal(
                company_key=ck, country="EG", signal_type="news", evidence="Routine update", quote="Routine update",
                evidence_url="https://zz-phase3-refresh.eg/news/1", source="test", source_kind="feed_news",
                published_text="2026-12-20", published_date=date(2026, 12, 20), expires_at=None,
                confidence=0.9, verifier_model="test",
            )
            ins_n, hi_n = __import__("agents.signal_collector.verifier", fromlist=["save_verified_signals"]).save_verified_signals(conn, ck, [news_sig], record_check=False)
            check(ins_n == 1 and hi_n == 0, "save_verified_signals returns hi=0 for low-intent 'news'")

            # Expired signal filtered out by scorer_svc.load_signals
            conn.execute(
                """INSERT INTO analytics.fact_signal (company_key, signal_type, country, evidence, evidence_url, source, published_date, expires_at)
                   VALUES (%s, 'tender', 'EG', 'Expired tender', 'https://zz-phase3-refresh.eg/tender/old', 'test', current_date - 40, current_date - 5),
                          (%s, 'tender', 'EG', 'Active tender', 'https://zz-phase3-refresh.eg/tender/new', 'test', current_date - 2, current_date + 20)""",
                (ck, ck),
            )
            loaded_sigs = scorer_svc.load_signals(conn, ck)
            loaded_urls = {r["evidence_url"] for r in loaded_sigs}
            check(
                "https://zz-phase3-refresh.eg/tender/new" in loaded_urls
                and "https://zz-phase3-refresh.eg/tender/old" not in loaded_urls,
                "scorer load_signals filters out expired (expires_at < current_date) signals",
            )

            # refresh_leads_for_company refreshes ONLY active watched scored lead, preserves need_score/band, queues priority-4 job
            refreshed = hi_count(conn, cid)
            check(refreshed == 1, f"refresh_leads_for_company refreshed exactly 1 active lead ({refreshed})")
            row_act = conn.execute("SELECT state, first_batch, need_score, band FROM app.ticket_leads WHERE lead_id = %s", (l_active,)).fetchone()
            check(
                row_act["state"] == "to_score" and row_act["first_batch"] is False
                and row_act["need_score"] == 60 and row_act["band"] == "warm",
                "active lead flipped to to_score/first_batch=False while preserving need_score=60/band='warm'",
            )
            row_canc = conn.execute("SELECT state FROM app.ticket_leads WHERE lead_id = %s", (l_cancelled,)).fetchone()
            row_exp = conn.execute("SELECT state FROM app.ticket_leads WHERE lead_id = %s", (l_expired,)).fetchone()
            check(row_canc["state"] == "scored" and row_exp["state"] == "scored",
                  "cancelled and expired-watch tickets left untouched")
            queued_job = conn.execute(
                "SELECT priority FROM work.jobs WHERE kind = 'score' AND key = %s AND state = 'queued'",
                (str(l_active),),
            ).fetchone()
            check(queued_job is not None and queued_job["priority"] == 4, "priority-4 score job enqueued for refreshed lead")
            # Second call on already-to_score lead is a no-op
            check(hi_count(conn, cid) == 0, "refresh_leads_for_company ignores already-to_score lead")

            # P2-1: End-to-end SignalCollector.handle_company auto-refresh + duplicate suppression
            conn.execute("DELETE FROM work.jobs WHERE kind = 'score' AND key = %s", (str(l_active),))
            conn.execute("UPDATE app.ticket_leads SET state = 'scored', first_batch = true WHERE lead_id = %s", (l_active,))
            comp_p3 = CompanyTarget(
                company_id=cid, company_key=ck, company_name="ZZ Phase3 Refresh Co",
                country="EG", city="Cairo", domain="zz-phase3-refresh.eg", website="https://zz-phase3-refresh.eg",
            )
            html_p3 = '<html><body><a href="/news/new-factory-2026">ZZ Phase3 Refresh Co opens a new factory in Cairo</a></body></html>'

            class _FakeP3Svc:
                async def db(self, fn, *args):
                    if fn is load_company:
                        return comp_p3
                    if fn is load_existing_signal_keys:
                        return load_existing_signal_keys(conn, *args)
                    return fn(*args)

                async def turn(self, _limit: str) -> None:
                    return None

            async def _mock_p3_llm(_s, _d, model=None, max_tokens=900, **_kw):
                return {"results": [{
                    "id": 1, "same_company": True, "is_event": True, "type": "expansion",
                    "date": (date.today() - timedelta(days=20)).isoformat(),
                    "quote": "ZZ Phase3 Refresh Co opens a new factory in Cairo",
                    "confidence": 0.93,
                }]}

            pf_p3 = PoliteFetcher(min_delay=0.0, transport=lambda u, h, t: FetchResult(url=u, final_url=u, status=200, outcome="ok", text=html_p3))
            sc_p3 = SignalCollector(fetcher=pf_p3, search_fetcher=lambda _q: [])
            with patch.object(llm, "available", return_value=True), patch.object(llm, "ask_json", side_effect=_mock_p3_llm):
                save_fn_1 = run(sc_p3.handle_company({"key": str(cid)}, _FakeP3Svc()))
            save_fn_1(conn)
            r1 = conn.execute("SELECT state, first_batch, need_score, band FROM app.ticket_leads WHERE lead_id = %s", (l_active,)).fetchone()
            j1 = conn.execute("SELECT priority FROM work.jobs WHERE kind = 'score' AND key = %s AND state = 'queued'", (str(l_active),)).fetchone()
            check(
                r1["state"] == "to_score" and r1["first_batch"] is False
                and r1["need_score"] == 60 and r1["band"] == "warm"
                and j1 is not None and j1["priority"] == 4,
                "handle_company fresh expansion signal auto-refreshes active lead (priority-4)",
            )

            # Reset lead to 'scored' and replay identical duplicate URL -> MUST NOT trigger re-score
            conn.execute("DELETE FROM work.jobs WHERE kind = 'score' AND key = %s", (str(l_active),))
            conn.execute("UPDATE app.ticket_leads SET state = 'scored', first_batch = true WHERE lead_id = %s", (l_active,))
            with patch.object(llm, "available", return_value=True), patch.object(llm, "ask_json", side_effect=_mock_p3_llm):
                save_fn_2 = run(sc_p3.handle_company({"key": str(cid)}, _FakeP3Svc()))
            save_fn_2(conn)
            r2 = conn.execute("SELECT state FROM app.ticket_leads WHERE lead_id = %s", (l_active,)).fetchone()
            j2 = conn.execute("SELECT 1 FROM work.jobs WHERE kind = 'score' AND key = %s AND state = 'queued'", (str(l_active),)).fetchone()
            check(r2["state"] == "scored" and j2 is None, "duplicate expansion signal does NOT trigger redundant re-score")

            # P1-1: build_kpi_report counts newly collected row with 20d-old published_date in last_7d (via collected_at)
            kpi_after = sc_report.build_kpi_report(conn, audit_sample=5)
            exp_row = next((r for r in kpi_after["signals_by_type"] if r["signal_type"] == "expansion"), None)
            site_row = next((r for r in kpi_after["signals_by_source_kind"] if r["source_kind"] == "company_site"), None)
            check(
                exp_row is not None and exp_row["last_7d"] >= 1
                and site_row is not None and site_row["last_7d"] >= 1,
                "build_kpi_report last_7d uses collected_at (counts 20d-old published_date collected today)",
            )

            raise psycopg.Rollback()

        leftover = conn.execute("SELECT count(*) AS n FROM core.companies WHERE company_key = 'd:zz-phase3-refresh.eg|EG'").fetchone()["n"]
        check(leftover == 0, "Phase 3 Postgres integration test rolled back cleanly (0 leftover rows)")


def main() -> None:
    test_http_and_polite_fetcher()
    test_entity_matcher()
    test_verifier_and_canonicalize()
    test_feeds_and_company_site()
    test_phase0_regressions()
    test_phase2_connectors()
    test_phase3_refresh_decouple_report()
    test_live_postgres_integration()
    if FAIL:
        print(f"\nFAILED ({len(FAIL)}): {FAIL}")
        raise SystemExit(1)
    print("\nall signal collector checks passed")


if __name__ == "__main__":
    main()
