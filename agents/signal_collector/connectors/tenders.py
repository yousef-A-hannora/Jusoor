"""Track A connector: public tender portals (SA Etimad, EG etenders.gov.eg, Kuwait CAPT, MODON/Zawya/Mubasher)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from urllib.parse import urljoin, urlparse

from agents.scorer.evidence import _MONTH_NAMES, extract_domain, fold_text, parse_date, scrub_pii_text
from agents.scorer.signals import contains_whole_phrase
from agents.signal_collector.connectors.rss_news import _is_same_domain, parse_feed_xml, strip_html
from agents.signal_collector.matcher import EntityMatcher
from agents.signal_collector.verifier import RawCandidate

_ANCHOR_RE = re.compile(
    r'<a\b[^>]*?\bhref\s*=\s*["\']([^"\'\s<>]+)["\'][^>]*>(.*?)</a>',
    re.IGNORECASE | re.DOTALL,
)
_REF_ID_RE = re.compile(
    r"(?:RFQ|RFP|REF|NO|رقم|مناقصة)\s*[:#\-]?\s*([A-Z0-9][A-Z0-9\-/]{3,24})",
    re.IGNORECASE,
)
_AR_DIGITS_MAP = str.maketrans({
    **{chr(0x0660 + i): str(i) for i in range(10)},
    **{chr(0x06F0 + i): str(i) for i in range(10)},
})
_DEADLINE_RE = re.compile(
    r"(?:deadline|closing(?:\s+date)?|due(?:\s+date)?|closes?\s+on|valid\s+until|submi(?:t|ssion)\s+by|"
    r"آخر\s+موعد|تاريخ\s+الانتهاء|ينتهي\s+في|موعد\s+الإغلاق|موعد\s+الاغلاق)"
    r"[\s:：\-]*(\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}[-/]\d{1,2}[-/]\d{4}|\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4}|[A-Za-z]{3,9}\s+\d{1,2},?\s+\d{4})",
    re.IGNORECASE,
)

_WINNER_TERMS: tuple[str, ...] = (
    "wins tender", "won tender", "wins contract", "won contract", "awarded contract",
    "awarded tender", "tender award", "wins bid", "won bid", "selected to supply",
    "ترسيه", "ترسية", "فازت بمناقصه", "فاز بمناقصه", "فازت بعقد", "فاز بعقد",
    "توقيع عقد توريد", "تمنح عقد", "اسناد مناقصه", "إسناد مناقصة",
)
_BUYER_TERMS: tuple[str, ...] = (
    "issues tender", "issued tender", "launches tender", "invites bids", "inviting bids",
    "request for quotation", "request for proposal", "rfq", "rfp", "public tender",
    "open tender", "e-tender", "tender notice", "seeks bids", "calling for bids",
    "طرح مناقصه", "مناقصه عامه", "مناقصه محدوده", "دعوه لتقديم عروض",
    "تطلب عروض اسعار", "تطرح مناقصه", "اعلان مناقصه", "إعلان مناقصة",
)

_FOLDED_WINNER = tuple(fold_text(t) for t in _WINNER_TERMS if fold_text(t))
_FOLDED_BUYER = tuple(fold_text(t) for t in _BUYER_TERMS if fold_text(t))


@dataclass(frozen=True)
class TenderItem:
    title: str
    url: str
    summary: str = ""
    reference_id: str | None = None
    published_text: str | None = None
    published_date: str | None = None
    expires_at: str | None = None
    role_hint: str = "buyer"
    outbound_urls: tuple[str, ...] = ()


def classify_tender_role(text: str | None) -> str:
    """Return 'winner' for awarded/won tenders, else 'buyer' (issuer/RFQ/RFP)."""
    folded = fold_text(text)
    if not folded:
        return "buyer"
    if any(contains_whole_phrase(folded, t) for t in _FOLDED_WINNER):
        return "winner"
    if any(contains_whole_phrase(folded, t) for t in _FOLDED_BUYER):
        return "buyer"
    return "buyer"


def extract_tender_deadline(text: str | None) -> date | None:
    if not text:
        return None
    normalized = str(text).translate(_AR_DIGITS_MAP)
    m = _DEADLINE_RE.search(normalized)
    if not m:
        return None
    raw = m.group(1).strip()
    # Handle DD/MM/YYYY explicitly since parse_date prefers YYYY-MM-DD.
    dmy = re.match(r"^(\d{1,2})[-/](\d{1,2})[-/](\d{4})$", raw)
    if dmy:
        try:
            return date(int(dmy.group(3)), int(dmy.group(2)), int(dmy.group(1)))
        except ValueError:
            return None
    # Handle British DD Month YYYY (e.g. 15 February 2027).
    dmy_word = re.match(r"^(\d{1,2})\s+([A-Za-z]{3,9})\s+(\d{4})$", raw)
    if dmy_word:
        mon = _MONTH_NAMES.get(dmy_word.group(2).lower())
        if mon:
            try:
                return date(int(dmy_word.group(3)), mon, int(dmy_word.group(1)))
            except ValueError:
                return None
    return parse_date(raw)


def _extract_ref_id(text: str | None) -> str | None:
    if not text:
        return None
    m = _REF_ID_RE.search(str(text))
    return m.group(1).strip() if m else None


def parse_tenders_feed(
    text: str,
    source_url: str,
    *,
    max_items: int = 100,
    reference_date: date | None = None,
) -> list[TenderItem]:
    """Parse tender RSS/Atom/sitemap/HTML into TenderItems, dropping already-expired tenders."""
    if not text or not text.strip():
        return []
    ref = reference_date or datetime.now(timezone.utc).date()
    stripped = text.lstrip("\ufeff").strip()
    out: list[TenderItem] = []

    if stripped.startswith(("<?xml", "<rss", "<feed", "<urlset")):
        for item in parse_feed_xml(stripped, max_items=max_items):
            combined = f"{item.title} {item.summary}".strip()
            deadline = extract_tender_deadline(combined)
            if deadline is not None and deadline < ref:
                continue
            out.append(TenderItem(
                title=scrub_pii_text(item.title)[:240],
                url=item.url,
                summary=scrub_pii_text(item.summary)[:800],
                reference_id=_extract_ref_id(combined),
                published_text=item.published_text,
                published_date=item.published_date,
                expires_at=deadline.isoformat() if deadline else None,
                role_hint=classify_tender_role(combined),
                outbound_urls=item.outbound_urls,
            ))
        return out

    seen: set[str] = set()
    for href, inner in _ANCHOR_RE.findall(text):
        full = urljoin(source_url, href.strip())
        if urlparse(full).scheme not in ("http", "https") or full in seen:
            continue
        clean = scrub_pii_text(strip_html(inner))
        if len(clean) < 12 or len(clean) > 300:
            continue
        folded = fold_text(clean)
        if not (any(contains_whole_phrase(folded, t) for t in _FOLDED_BUYER) or any(contains_whole_phrase(folded, t) for t in _FOLDED_WINNER)):
            continue
        deadline = extract_tender_deadline(clean)
        if deadline is not None and deadline < ref:
            continue
        seen.add(full)
        out.append(TenderItem(
            title=clean[:240],
            url=full,
            summary=clean[:800],
            reference_id=_extract_ref_id(clean),
            expires_at=deadline.isoformat() if deadline else None,
            role_hint=classify_tender_role(clean),
        ))
        if len(out) >= max_items:
            break
    return out


def match_tenders(
    items: list[TenderItem],
    matcher: EntityMatcher,
    *,
    source: str,
    country_hint: str | None = None,
    feed_url: str | None = None,
    reference_date: date | None = None,
) -> list[RawCandidate]:
    """Reverse-match TenderItems to core.companies while excluding the portal's own host."""
    ref = reference_date or datetime.now(timezone.utc).date()
    portal_dom = extract_domain(feed_url) or extract_domain(source)
    out: list[RawCandidate] = []
    for item in items:
        if item.expires_at:
            exp_d = parse_date(item.expires_at)
            if exp_d is not None and exp_d < ref:
                continue
        combined = f"{item.title} {item.summary}".strip()
        url_for_match = None if _is_same_domain(item.url, portal_dom) else item.url
        outbound_for_match = [u for u in item.outbound_urls if not _is_same_domain(u, portal_dom)]
        match = matcher.match(
            combined,
            url=url_for_match,
            country_hint=country_hint,
            outbound_domains=outbound_for_match,
        )
        if match is None:
            continue
        text_parts = [item.summary or item.title]
        if item.reference_id and item.reference_id not in text_parts[0]:
            text_parts.append(f"Ref: {item.reference_id}")
        if item.expires_at:
            text_parts.append(f"Deadline: {item.expires_at}")
        out.append(RawCandidate(
            company=match.company,
            url=item.url,
            title=item.title,
            text=scrub_pii_text(" | ".join(text_parts))[:800],
            source=source,
            source_kind="feed_tender",
            published_text=item.published_text,
            published_date=item.published_date,
            expires_at=item.expires_at,
            default_signal_type="tender",
            role_hint=item.role_hint,
        ))
    return out
