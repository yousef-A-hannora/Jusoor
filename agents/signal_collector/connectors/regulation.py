"""Track A connector: public regulatory notices/bulletins (SFDA, NFSA, EDA)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse

from agents.scorer.evidence import extract_domain, parse_date, scrub_pii_text
from agents.signal_collector.connectors.rss_news import _is_same_domain, parse_feed_xml, strip_html
from agents.signal_collector.matcher import EntityMatcher
from agents.signal_collector.verifier import RawCandidate

_ANCHOR_RE = re.compile(
    r'<a\b[^>]*?\bhref\s*=\s*["\']([^"\'\s<>]+)["\'][^>]*>(.*?)</a>',
    re.IGNORECASE | re.DOTALL,
)
_REG_PATH_HINT = re.compile(
    r"(news|notice|bulletin|circular|alert|approval|license|registration|recall|press|تعميم|قرار|اعتماد|ترخيص|بيان|أخبار)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class RegulationNotice:
    title: str
    url: str
    summary: str = ""
    published_text: str | None = None
    published_date: str | None = None
    outbound_urls: tuple[str, ...] = ()


def parse_regulation_feed(
    text: str,
    source_url: str,
    *,
    max_items: int = 100,
) -> list[RegulationNotice]:
    """Parse regulatory RSS/Atom/sitemap XML OR HTML bulletin lists into RegulationNotices."""
    if not text or not text.strip():
        return []
    stripped = text.lstrip("\ufeff").strip()
    out: list[RegulationNotice] = []

    if stripped.startswith(("<?xml", "<rss", "<feed", "<urlset")):
        for item in parse_feed_xml(stripped, max_items=max_items):
            out.append(RegulationNotice(
                title=scrub_pii_text(item.title)[:240],
                url=item.url,
                summary=scrub_pii_text(item.summary)[:800],
                published_text=item.published_text,
                published_date=item.published_date,
                outbound_urls=item.outbound_urls,
            ))
        return out

    seen: set[str] = set()
    for href, inner in _ANCHOR_RE.findall(text):
        full = urljoin(source_url, href.strip())
        parsed = urlparse(full)
        if parsed.scheme not in ("http", "https") or full in seen:
            continue
        title = scrub_pii_text(strip_html(inner))
        if len(title) < 12 or len(title) > 280:
            continue
        if not (_REG_PATH_HINT.search(parsed.path) or _REG_PATH_HINT.search(title)):
            continue
        seen.add(full)
        date_m = re.search(r"(20\d{2}[-/]\d{1,2}[-/]\d{1,2})", full)
        pd = parse_date(date_m.group(1)).isoformat() if date_m and parse_date(date_m.group(1)) else None
        out.append(RegulationNotice(
            title=title[:240],
            url=full,
            summary=title[:600],
            published_date=pd,
        ))
        if len(out) >= max_items:
            break
    return out


def match_regulation_notices(
    notices: list[RegulationNotice],
    matcher: EntityMatcher,
    *,
    source: str,
    regulator_name: str = "",
    country_hint: str | None = None,
    feed_url: str | None = None,
) -> list[RawCandidate]:
    """Reverse-match RegulationNotices to core.companies while excluding the regulator's own host."""
    reg_dom = extract_domain(feed_url) or extract_domain(source)
    out: list[RawCandidate] = []
    for notice in notices:
        url_for_match = None if _is_same_domain(notice.url, reg_dom) else notice.url
        outbound_for_match = [u for u in notice.outbound_urls if not _is_same_domain(u, reg_dom)]
        combined = f"{notice.title} {notice.summary}".strip()
        match = matcher.match(
            combined,
            url=url_for_match,
            country_hint=country_hint,
            outbound_domains=outbound_for_match,
        )
        if match is None:
            continue
        prefix = f"[{regulator_name}] " if regulator_name and regulator_name.lower() not in notice.title.lower() else ""
        out.append(RawCandidate(
            company=match.company,
            url=notice.url,
            title=scrub_pii_text(f"{prefix}{notice.title}")[:240],
            text=scrub_pii_text(notice.summary or notice.title)[:800],
            source=source,
            source_kind="feed_regulation",
            published_text=notice.published_text,
            published_date=notice.published_date,
            default_signal_type="regulation",
            role_hint="issuer",
        ))
    return out
