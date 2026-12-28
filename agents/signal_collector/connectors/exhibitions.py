"""Track A connector: seasonal trade-show exhibitor catalogues (Gulfood, Saudi Food Show, Food Africa, Plastex, Big 5, Arab Health)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

from agents.scorer.evidence import extract_domain, parse_date, scrub_pii_text
from agents.signal_collector.connectors.rss_news import _is_same_domain, parse_feed_xml
from agents.signal_collector.matcher import EntityMatcher
from agents.signal_collector.verifier import RawCandidate

_CONTAINER_TAGS = frozenset({"li", "div", "article", "tr"})
_HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6", "strong", "b"})
_ANCHOR_RE = re.compile(
    r'<a\b[^>]*?\bhref\s*=\s*["\']([^"\'\s<>]+)["\'][^>]*>(.*?)</a>',
    re.IGNORECASE | re.DOTALL,
)
_SOCIAL_HOSTS = frozenset({
    "facebook.com", "instagram.com", "twitter.com", "x.com", "linkedin.com", "youtube.com", "tiktok.com",
})
_GENERIC_LINK_TEXT = frozenset({"website", "visit website", "more info", "view profile", "profile", "details"})


@dataclass(frozen=True)
class ExhibitorEntry:
    name: str
    url: str
    website_url: str | None = None
    summary: str = ""
    event_date: str | None = None
    outbound_urls: tuple[str, ...] = ()


def _is_social(url: str) -> bool:
    dom = extract_domain(url) or ""
    return any(dom == s or dom.endswith("." + s) for s in _SOCIAL_HOSTS)


class _ExhibitorCardParser(HTMLParser):
    """Depth-tracking HTML parser so nested <div> logos/badges inside exhibitor cards never truncate extraction."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.cards: list[dict[str, object]] = []
        self._depth = 0
        self._card_start_depth: int | None = None
        self._cur_heading_tag: str | None = None
        self._cur_href: str | None = None
        self._heading_buf: list[str] = []
        self._anchor_buf: list[str] = []
        self._text_buf: list[str] = []
        self._headings: list[str] = []
        self._anchors: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if t in _CONTAINER_TAGS:
            self._depth += 1
            if self._card_start_depth is None and "exhibitor" in attr_map.get("class", "").lower():
                self._card_start_depth = self._depth
                self._headings = []
                self._anchors = []
                self._text_buf = []
                self._heading_buf = []
                self._anchor_buf = []
                self._cur_heading_tag = None
                self._cur_href = None
            return
        if self._card_start_depth is None:
            return
        if t in _HEADING_TAGS and self._cur_heading_tag is None:
            self._cur_heading_tag = t
            self._heading_buf = []
        elif t == "a" and attr_map.get("href"):
            self._cur_href = attr_map["href"].strip()
            self._anchor_buf = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if self._card_start_depth is not None:
            if t == self._cur_heading_tag:
                h_txt = " ".join("".join(self._heading_buf).split())
                if h_txt:
                    self._headings.append(h_txt)
                self._cur_heading_tag = None
                self._heading_buf = []
            elif t == "a" and self._cur_href is not None:
                a_txt = " ".join("".join(self._anchor_buf).split())
                self._anchors.append((self._cur_href, a_txt))
                self._cur_href = None
                self._anchor_buf = []
        if t in _CONTAINER_TAGS:
            if self._card_start_depth is not None and self._depth == self._card_start_depth:
                self.cards.append({
                    "headings": self._headings,
                    "anchors": self._anchors,
                    "text": " ".join("".join(self._text_buf).split()),
                })
                self._card_start_depth = None
            self._depth = max(0, self._depth - 1)

    def handle_data(self, data: str) -> None:
        if self._card_start_depth is None:
            return
        self._text_buf.append(data + " ")
        if self._cur_heading_tag is not None:
            self._heading_buf.append(data)
        if self._cur_href is not None:
            self._anchor_buf.append(data)


def parse_exhibitors_page(
    text: str,
    source_url: str,
    *,
    event_name: str = "",
    event_date: str | None = None,
    max_items: int = 200,
) -> list[ExhibitorEntry]:
    """Parse exhibitor RSS/Atom/sitemap XML OR HTML catalogue pages into ExhibitorEntries."""
    if not text or not text.strip():
        return []
    event_dom = extract_domain(source_url)
    parsed_event_date = parse_date(event_date).isoformat() if event_date and parse_date(event_date) else None
    stripped = text.lstrip("\ufeff").strip()
    out: list[ExhibitorEntry] = []

    if stripped.startswith(("<?xml", "<rss", "<feed", "<urlset")):
        for item in parse_feed_xml(stripped, max_items=max_items):
            official = next(
                (u for u in item.outbound_urls if not _is_same_domain(u, event_dom) and not _is_social(u)),
                None,
            )
            out.append(ExhibitorEntry(
                name=scrub_pii_text(item.title)[:200],
                url=item.url,
                website_url=official,
                summary=scrub_pii_text(item.summary)[:500],
                event_date=item.published_date or parsed_event_date,
                outbound_urls=tuple(u for u in item.outbound_urls if not _is_same_domain(u, event_dom)),
            ))
        return out

    # HTML exhibitor cards via nesting-aware parser
    parser = _ExhibitorCardParser()
    parser.feed(text)
    parser.close()
    seen: set[str] = set()
    for card in parser.cards:
        headings = card["headings"]  # type: ignore[assignment]
        anchors = card["anchors"]  # type: ignore[assignment]
        name = scrub_pii_text(headings[0]) if headings else ""  # type: ignore[index]
        detail_url = source_url
        official: str | None = None
        outbound: list[str] = []
        for href, a_txt in anchors:  # type: ignore[union-attr]
            full = urljoin(source_url, href.strip())
            if urlparse(full).scheme not in ("http", "https"):
                continue
            if not name:
                cand_name = scrub_pii_text(a_txt)
                if 2 <= len(cand_name) <= 160 and cand_name.lower() not in _GENERIC_LINK_TEXT:
                    name = cand_name
            if _is_same_domain(full, event_dom):
                detail_url = full
            elif not _is_social(full):
                if official is None:
                    official = full
                outbound.append(full)
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        summary = scrub_pii_text(str(card["text"]))[:400]
        out.append(ExhibitorEntry(
            name=name[:200],
            url=detail_url,
            website_url=official,
            summary=summary or (f"Exhibiting at {event_name}" if event_name else name),
            event_date=parsed_event_date,
            outbound_urls=tuple(outbound[:5]),
        ))
        if len(out) >= max_items:
            return out

    # Fallback: external anchors on simple HTML exhibitor directories
    if not out:
        for href, inner in _ANCHOR_RE.findall(text):
            full = urljoin(source_url, href.strip())
            if urlparse(full).scheme not in ("http", "https") or _is_same_domain(full, event_dom) or _is_social(full):
                continue
            name = scrub_pii_text(" ".join(re.sub(r"<[^>]+>", " ", inner).split()))
            if len(name) < 3 or len(name) > 160 or name.lower() in seen:
                continue
            seen.add(name.lower())
            out.append(ExhibitorEntry(
                name=name,
                url=source_url,
                website_url=full,
                summary=f"{name} exhibits at {event_name}".strip() if event_name else name,
                event_date=parsed_event_date,
                outbound_urls=(full,),
            ))
            if len(out) >= max_items:
                break
    return out


def match_exhibitors(
    entries: list[ExhibitorEntry],
    matcher: EntityMatcher,
    *,
    source: str,
    event_name: str = "",
    country_hint: str | None = None,
    feed_url: str | None = None,
    reference_date: date | None = None,
) -> list[RawCandidate]:
    """Reverse-match ExhibitorEntries to core.companies (official website domain preferred, event host skipped)."""
    ref = reference_date or datetime.now(timezone.utc).date()
    event_dom = extract_domain(feed_url) or extract_domain(source)
    out: list[RawCandidate] = []
    for entry in entries:
        outbound = [
            u for u in (([entry.website_url] if entry.website_url else []) + list(entry.outbound_urls))
            if u and not _is_same_domain(u, event_dom) and not _is_social(u)
        ]
        url_for_match = None if _is_same_domain(entry.url, event_dom) else entry.url
        blob = f"{entry.name} {event_name} {entry.summary}".strip()
        match = matcher.match(
            blob,
            url=url_for_match,
            entity_hint=entry.name or None,
            country_hint=country_hint,
            outbound_domains=outbound,
        )
        if match is None:
            continue
        ev_d = parse_date(entry.event_date) if entry.event_date else None
        expires = ev_d.isoformat() if (ev_d is not None and ev_d > ref) else None
        label = event_name or source
        title = scrub_pii_text(f"{entry.name} exhibits at {label}")[:240]
        text = scrub_pii_text(entry.summary or title)[:600]
        out.append(RawCandidate(
            company=match.company,
            url=entry.url,
            title=title,
            text=text,
            source=source,
            source_kind="feed_exhibition",
            published_text=entry.event_date,
            published_date=entry.event_date,
            expires_at=expires,
            default_signal_type="trade_show",
        ))
    return out
