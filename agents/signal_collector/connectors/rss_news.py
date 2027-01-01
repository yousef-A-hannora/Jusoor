"""RSS 2.0, Atom, and XML sitemap/sitemapindex parser for Track A news, exchanges, and OEM press rooms."""

from __future__ import annotations

import email.utils
import html
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from urllib.parse import unquote, urlparse

from agents.scorer.evidence import extract_domain, parse_date
from agents.signal_collector.matcher import EntityMatcher
from agents.signal_collector.verifier import RawCandidate


def _parse_feed_date(raw: str | None) -> str | None:
    if not raw:
        return None
    try:
        dt = email.utils.parsedate_to_datetime(str(raw).strip())
        if dt is not None:
            return dt.date().isoformat()
    except (TypeError, ValueError, IndexError):
        pass
    parsed = parse_date(raw)
    return parsed.isoformat() if parsed else None


_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_ANCHOR_HREF_RE = re.compile(
    r'<a\b[^>]*?\bhref\s*=\s*["\'](https?://[^"\'\s<>]+)["\']',
    re.IGNORECASE,
)


@dataclass(frozen=True)
class FeedItem:
    title: str
    url: str
    summary: str = ""
    published_text: str | None = None
    published_date: str | None = None
    outbound_urls: tuple[str, ...] = ()


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if "}" in tag else tag.lower()


def strip_html(raw: str | None) -> str:
    if not raw:
        return ""
    unescaped = html.unescape(str(raw))
    no_tags = _TAG_RE.sub(" ", unescaped)
    return _WS_RE.sub(" ", no_tags).strip()


def _extract_anchor_urls(raw_html: str | None, limit: int = 10) -> tuple[str, ...]:
    """Extract outbound HTTP(S) links strictly from <a href=...> tags (ignoring <img src=...>)."""
    if not raw_html:
        return ()
    unescaped = html.unescape(str(raw_html))
    seen: list[str] = []
    for href in _ANCHOR_HREF_RE.findall(unescaped):
        cleaned = href.strip()
        if cleaned and cleaned not in seen:
            seen.append(cleaned)
            if len(seen) >= limit:
                break
    return tuple(seen)


def _child_text(elem: ET.Element, *names: str) -> str:
    """Return text of the highest-priority matching child tag in `names` order."""
    by_tag: dict[str, str] = {}
    for child in elem:
        text = (child.text or "").strip()
        if text:
            tag = _local(child.tag)
            if tag not in by_tag:
                by_tag[tag] = text
    for name in names:
        val = by_tag.get(name.lower())
        if val:
            return val
    return ""


def parse_sitemap_index(xml_text: str, max_sitemaps: int = 5) -> list[str]:
    """Return child <sitemap><loc> URLs from a <sitemapindex>, sorted by lastmod DESC (undated last)."""
    if not xml_text or not xml_text.strip() or max_sitemaps <= 0:
        return []
    cleaned = xml_text.lstrip("\ufeff").strip()
    try:
        root = ET.fromstring(cleaned)
    except ET.ParseError:
        return []
    if _local(root.tag) != "sitemapindex":
        return []

    entries: list[tuple[str, str | None, str]] = []
    for node in root:
        if _local(node.tag) != "sitemap":
            continue
        loc = _child_text(node, "loc")
        if not loc.startswith(("http://", "https://")):
            continue
        lastmod_raw = _child_text(node, "lastmod")
        pub_date = _parse_feed_date(lastmod_raw) if lastmod_raw else None
        entries.append((loc, pub_date, lastmod_raw))

    entries.sort(key=lambda e: (1 if e[1] else 0, e[1] or "", e[2]), reverse=True)
    out: list[str] = []
    seen: set[str] = set()
    for loc, _, _ in entries:
        if loc not in seen:
            seen.add(loc)
            out.append(loc)
            if len(out) >= int(max_sitemaps):
                break
    return out


def parse_feed_xml(xml_text: str, *, max_items: int = 100) -> list[FeedItem]:
    """Parse RSS 2.0, Atom, or XML <urlset> sitemap content into normalized FeedItems."""
    if not xml_text or not xml_text.strip() or max_items <= 0:
        return []
    cleaned = xml_text.lstrip("\ufeff").strip()
    try:
        root = ET.fromstring(cleaned)
    except ET.ParseError:
        return []

    root_tag = _local(root.tag)
    items: list[FeedItem] = []

    if root_tag == "urlset":
        raw_urls: list[tuple[str, str | None, str | None]] = []
        for node in root:
            if _local(node.tag) != "url":
                continue
            loc = _child_text(node, "loc")
            if not loc or not loc.startswith(("http://", "https://")):
                continue
            lastmod = _child_text(node, "lastmod") or None
            pub_date = _parse_feed_date(lastmod)
            raw_urls.append((loc, lastmod, pub_date))

        # Sort by published_date DESC (undated last) before slicing [:max_items].
        raw_urls.sort(key=lambda u: (1 if u[2] else 0, u[2] or "", u[1] or ""), reverse=True)
        for loc, lastmod, pub_date in raw_urls[: max_items]:
            slug = unquote(urlparse(loc).path.rstrip("/").rsplit("/", 1)[-1]).replace("-", " ").replace("_", " ")
            items.append(FeedItem(
                title=slug[:240] or loc,
                url=loc,
                summary=slug[:400],
                published_text=lastmod,
                published_date=pub_date,
            ))
        return items

    if root_tag == "feed":  # Atom
        for entry in root:
            if _local(entry.tag) != "entry":
                continue
            title = strip_html(_child_text(entry, "title"))
            link = ""
            for child in entry:
                if _local(child.tag) == "link":
                    href = child.attrib.get("href", "").strip()
                    rel = child.attrib.get("rel", "alternate").lower()
                    if href and rel in ("alternate", ""):
                        link = href
                        break
                    if href and not link:
                        link = href
            if not link or not link.startswith(("http://", "https://")):
                continue
            raw_sum = _child_text(entry, "summary", "content")
            summary = strip_html(raw_sum)
            pub = _child_text(entry, "published", "updated") or None
            outbound = _extract_anchor_urls(raw_sum, limit=10)
            items.append(FeedItem(
                title=title,
                url=link,
                summary=summary[:1000],
                published_text=pub,
                published_date=_parse_feed_date(pub),
                outbound_urls=outbound,
            ))
            if len(items) >= max_items:
                break
        return items

    # RSS 2.0 / RDF
    for node in root.iter():
        if _local(node.tag) != "item":
            continue
        title = strip_html(_child_text(node, "title"))
        link = _child_text(node, "link")
        if not link.startswith(("http://", "https://")):
            guid = _child_text(node, "guid")
            link = guid if guid.startswith(("http://", "https://")) else ""
        if not link:
            continue
        raw_desc = _child_text(node, "description", "encoded")
        summary = strip_html(raw_desc)
        pub = _child_text(node, "pubDate", "date") or None
        outbound = _extract_anchor_urls(raw_desc, limit=10)
        items.append(FeedItem(
            title=title,
            url=link,
            summary=summary[:1000],
            published_text=pub,
            published_date=_parse_feed_date(pub),
            outbound_urls=outbound,
        ))
        if len(items) >= max_items:
            break
    return items


def _is_same_domain(url_or_host: str | None, publisher_domain: str | None) -> bool:
    if not url_or_host or not publisher_domain:
        return False
    dom = extract_domain(url_or_host)
    if not dom:
        return False
    return dom == publisher_domain or dom.endswith("." + publisher_domain)


def match_feed_items(
    items: list[FeedItem],
    matcher: EntityMatcher,
    *,
    source: str,
    source_kind: str = "feed_news",
    country_hint: str | None = None,
    default_signal_type: str | None = None,
    feed_url: str | None = None,
) -> list[RawCandidate]:
    """Reverse-match parsed FeedItems to core.companies via deterministic EntityMatcher."""
    publisher_dom = extract_domain(feed_url) or extract_domain(source)
    out: list[RawCandidate] = []
    for item in items:
        combined = f"{item.title} {item.summary}".strip()
        url_for_match = None if _is_same_domain(item.url, publisher_dom) else item.url
        outbound_for_match = [
            u for u in item.outbound_urls if not _is_same_domain(u, publisher_dom)
        ]
        match = matcher.match(
            combined,
            url=url_for_match,
            country_hint=country_hint,
            outbound_domains=outbound_for_match,
        )
        if match is None:
            continue
        out.append(RawCandidate(
            company=match.company,
            url=item.url,
            title=item.title,
            text=item.summary or item.title,
            source=source,
            source_kind=source_kind,
            published_text=item.published_text,
            published_date=item.published_date,
            default_signal_type=default_signal_type,
        ))
    return out
