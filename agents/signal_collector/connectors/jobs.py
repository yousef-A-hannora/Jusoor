"""Track A/B connector: B2B industrial hiring (schema.org JobPosting JSON-LD + public job-board feeds)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import urljoin, urlparse

from agents.scorer.evidence import extract_domain, fold_text, parse_date, scrub_pii_text
from agents.scorer.live_search import _SOCIAL_SKIP_HOSTS
from agents.scorer.signals import contains_whole_phrase
from agents.signal_collector.connectors.rss_news import _is_same_domain, parse_feed_xml, strip_html
from agents.signal_collector.matcher import EntityMatcher
from agents.signal_collector.verifier import RawCandidate

MAX_POSTING_AGE_DAYS = 90
BURST_WINDOW_DAYS = 30

_JSONLD_SCRIPT_RE = re.compile(
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)
_ANCHOR_RE = re.compile(
    r'<a\b[^>]*?\bhref\s*=\s*["\']([^"\'\s<>]+)["\'][^>]*>(.*?)</a>',
    re.IGNORECASE | re.DOTALL,
)
_LINKEDIN_PROFILE_RE = re.compile(
    r"(?:https?://)?(?:(?:[a-z]{2,3}|www)\.)?linkedin\.com/in/[^\s\"'<>)]+",
    re.IGNORECASE,
)

# High-intent B2B industrial / procurement / plant / regulatory / export role keywords (EN + AR).
_B2B_ROLE_TERMS: tuple[str, ...] = (
    # English
    "procurement", "purchasing", "buyer", "supply chain", "logistics manager",
    "warehouse manager", "plant manager", "factory manager", "production manager",
    "operations manager", "manufacturing", "factory", "packaging engineer",
    "packaging specialist", "process engineer", "industrial engineer",
    "commissioning", "maintenance engineer", "maintenance manager",
    "quality assurance", "quality control", "qa manager", "qc manager",
    "food safety", "haccp", "iso ", "sfda", "nfsa", "regulatory affairs",
    "export manager", "export specialist", "import export", "r&d manager",
    "formulation", "production line", "head of operations", "head of supply",
    "head of procurement", "materials manager", "inventory manager",
    "planning manager", "demand planner", "supply planner",
    # Arabic (folded via fold_text)
    "مشتريات", "سلاسل امداد", "سلسله امداد", "امداد وتموين", "توريد",
    "مدير مصنع", "مدير انتاج", "مهندس انتاج", "مهندس تغليف", "اخصائي تغليف",
    "مهندس تعبئه", "مهندس عمليات", "مهندس صناعي", "مهندس صيانه", "مدير صيانه",
    "ضبط جوده", "توكيد جوده", "ضمان جوده", "مدير جوده", "سلامه غذاء",
    "سلامه غذائي", "سلامه وامن غذائي", "امن غذائي", "سلامه الاغذيه",
    "شؤون تنظيميه", "الشؤون التنظيميه", "تصدير", "مدير تصدير", "تخطيط انتاج",
    "مدير لوجستيات", "مدير مخازن", "مستودعات", "خط انتاج",
)

# Consumer/retail/branch noise explicitly dropped even if another word looks generic.
_NOISE_ROLE_TERMS: tuple[str, ...] = (
    # English
    "cashier", "barista", "waiter", "waitress", "delivery driver", "rider",
    "courier", "store sales", "retail sales", "shop assistant", "sales associate",
    "counter staff", "kitchen crew", "dishwasher", "hostess", "receptionist",
    "call center", "telesales", "branch accountant", "storekeeper", "merchandiser",
    "promoter", "security guard", "cleaner", "janitor", "office boy",
    # Arabic (folded) — specific guard/janitor phrases so "أمن غذائي" (food safety) is never dropped.
    "كاشير", "باريستا", "ويتر", "نادل", "سائق", "مندوب توصيل", "طيار",
    "مندوب مبيعات تجزئه", "مبيعات تجزئه", "بائع", "محاسب فرع", "خدمه عملاء",
    "كول سنتر", "موظف استقبال", "فرد امن", "حارس امن", "موظف امن", "عامل امن",
    "مشرف امن", "عامل نظافه", "عمال نظافه", "بوفيه", "مروج",
)

_FOLDED_B2B = tuple(fold_text(t) for t in _B2B_ROLE_TERMS if fold_text(t))
_FOLDED_NOISE = tuple(fold_text(t) for t in _NOISE_ROLE_TERMS if fold_text(t))


@dataclass(frozen=True)
class JobPosting:
    title: str
    url: str
    company_name: str = ""
    company_domain: str = ""
    location: str = ""
    summary: str = ""
    published_date: str | None = None
    outbound_urls: tuple[str, ...] = ()


def _sanitize_job_text(raw: str | None) -> str:
    """Scrub personal emails, phones, and employee LinkedIn /in/ profile URLs."""
    if not raw:
        return ""
    no_li = _LINKEDIN_PROFILE_RE.sub("", str(raw))
    return scrub_pii_text(no_li).strip()


def is_b2b_industrial_role(title: str | None) -> bool:
    """True when `title` matches a high-intent B2B industrial/procurement role and is NOT retail/consumer noise."""
    folded = fold_text(title)
    if not folded:
        return False
    if any(contains_whole_phrase(folded, term) for term in _FOLDED_NOISE):
        return False
    return any(contains_whole_phrase(folded, term) for term in _FOLDED_B2B)


def _walk_jsonld_jobs(node: Any) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if isinstance(node, list):
        for item in node:
            found.extend(_walk_jsonld_jobs(item))
    elif isinstance(node, dict):
        raw_type = node.get("@type")
        types = raw_type if isinstance(raw_type, list) else [raw_type]
        if any(str(t or "").strip().lower() == "jobposting" for t in types):
            found.append(node)
        if "@graph" in node:
            found.extend(_walk_jsonld_jobs(node["@graph"]))
    return found


def extract_job_postings_jsonld(html_text: str, base_url: str) -> list[JobPosting]:
    """Extract schema.org JobPosting JSON-LD blocks (ignoring contact/hiringManager/author PII)."""
    if not html_text:
        return []
    out: list[JobPosting] = []
    seen_keys: set[tuple[str, str]] = set()
    for raw_block in _JSONLD_SCRIPT_RE.findall(html_text):
        cleaned = raw_block.strip()
        if not cleaned:
            continue
        try:
            data = json.loads(cleaned)
        except json.JSONDecodeError:
            continue
        for node in _walk_jsonld_jobs(data):
            title = _sanitize_job_text(strip_html(str(node.get("title") or "")))
            if not title:
                continue
            raw_url = str(node.get("url") or node.get("sameAs") or "").strip()
            job_url = urljoin(base_url, raw_url) if raw_url else base_url
            if urlparse(job_url).scheme not in ("http", "https") or "/in/" in job_url.lower():
                job_url = base_url

            # Explicitly ignore PII fields: hiringManager, contact, contactPoint, author, email, telephone.
            org = node.get("hiringOrganization")
            comp_name = ""
            comp_dom = ""
            if isinstance(org, dict):
                comp_name = _sanitize_job_text(str(org.get("name") or ""))
                same_as_raw = org.get("sameAs")
                same_as_list = same_as_raw if isinstance(same_as_raw, list) else ([same_as_raw] if isinstance(same_as_raw, str) else [])
                candidates_urls = list(same_as_list)
                if isinstance(org.get("url"), str):
                    candidates_urls.append(org["url"])
                for cand_u in candidates_urls:
                    if not isinstance(cand_u, str):
                        continue
                    dom = extract_domain(cand_u) or ""
                    if not dom:
                        continue
                    if dom == "linkedin.com" or dom.endswith(".linkedin.com") or any(
                        dom == s or dom.endswith("." + s) for s in _SOCIAL_SKIP_HOSTS
                    ):
                        continue
                    comp_dom = dom
                    break

            loc_parts: list[str] = []
            job_loc = node.get("jobLocation")
            loc_items = job_loc if isinstance(job_loc, list) else ([job_loc] if isinstance(job_loc, dict) else [])
            for loc in loc_items:
                addr = loc.get("address") if isinstance(loc, dict) else None
                if isinstance(addr, dict):
                    for k in ("addressLocality", "addressRegion", "addressCountry"):
                        v = str(addr.get(k) or "").strip()
                        if v and v not in loc_parts:
                            loc_parts.append(v)

            raw_date = node.get("datePosted") or node.get("validFrom")
            parsed_d = parse_date(str(raw_date)) if raw_date else None
            summary = _sanitize_job_text(strip_html(str(node.get("description") or "")))[:400]

            key = (job_url, fold_text(title))
            if key in seen_keys:
                continue
            seen_keys.add(key)
            out.append(JobPosting(
                title=title[:200],
                url=job_url,
                company_name=comp_name[:160],
                company_domain=comp_dom,
                location=", ".join(loc_parts)[:120],
                summary=summary,
                published_date=parsed_d.isoformat() if parsed_d else None,
            ))
    return out


def parse_jobs_feed(
    text: str,
    source_url: str,
    *,
    max_items: int = 100,
) -> list[JobPosting]:
    """Parse public job-board RSS/Atom/sitemap XML OR HTML pages (JSON-LD + job anchors)."""
    if not text or not text.strip():
        return []
    stripped = text.lstrip("\ufeff").strip()
    if stripped.startswith("<?xml") or stripped.startswith("<rss") or stripped.startswith("<feed") or stripped.startswith("<urlset"):
        out: list[JobPosting] = []
        for item in parse_feed_xml(stripped, max_items=max_items):
            # Drop employee LinkedIn profile links before storing outbound_urls.
            safe_outbound = tuple(u for u in item.outbound_urls if "/in/" not in u.lower())
            out.append(JobPosting(
                title=_sanitize_job_text(item.title)[:200],
                url=item.url,
                summary=_sanitize_job_text(item.summary)[:500],
                published_date=item.published_date,
                outbound_urls=safe_outbound,
            ))
        return out

    # HTML: prefer structured JobPosting JSON-LD; fall back to job links on page.
    jsonld_jobs = extract_job_postings_jsonld(text, source_url)
    if jsonld_jobs:
        return jsonld_jobs[:max_items]

    base_dom = extract_domain(source_url)
    out = []
    seen: set[str] = set()
    for href, inner in _ANCHOR_RE.findall(text):
        full = urljoin(source_url, href.strip())
        if urlparse(full).scheme not in ("http", "https") or "/in/" in full.lower():
            continue
        if full in seen:
            continue
        title = _sanitize_job_text(strip_html(inner))
        if len(title) < 6 or len(title) > 200:
            continue
        if not is_b2b_industrial_role(title):
            continue
        seen.add(full)
        safe_outbound = () if _is_same_domain(full, base_dom) else (full,)
        out.append(JobPosting(
            title=title,
            url=full,
            outbound_urls=safe_outbound,
        ))
        if len(out) >= max_items:
            break
    return out


def aggregate_job_bursts(
    postings: list[JobPosting],
    matcher: EntityMatcher,
    *,
    source: str,
    country_hint: str | None = None,
    feed_url: str | None = None,
    reference_date: date | None = None,
    max_age_days: int = MAX_POSTING_AGE_DAYS,
    burst_window_days: int = BURST_WINDOW_DAYS,
) -> list[RawCandidate]:
    """Filter B2B roles, match companies, drop >90d postings, and collapse 30d bursts into 1 RawCandidate per company."""
    ref = reference_date or datetime.now(timezone.utc).date()
    board_dom = extract_domain(feed_url) or extract_domain(source)

    grouped: dict[str, list[tuple[date | None, JobPosting, Any]]] = {}
    for post in postings:
        if not is_b2b_industrial_role(post.title):
            continue
        pub_d = parse_date(post.published_date) if post.published_date else None
        if pub_d is not None and (pub_d > ref + timedelta(days=1) or (ref - pub_d).days > max_age_days):
            continue

        blob = " ".join(x for x in (post.company_name, post.title, post.location, post.summary) if x)
        url_for_match = None if _is_same_domain(post.url, board_dom) else post.url
        outbound_for_match = [
            u for u in post.outbound_urls
            if "/in/" not in u.lower() and not _is_same_domain(u, board_dom)
        ]
        if post.company_domain and not _is_same_domain(post.company_domain, board_dom):
            outbound_for_match.insert(0, f"https://{post.company_domain}")

        match = matcher.match(
            blob,
            url=url_for_match,
            entity_hint=post.company_name or None,
            country_hint=country_hint,
            outbound_domains=outbound_for_match,
        )
        if match is None:
            continue
        grouped.setdefault(match.company.company_key, []).append((pub_d, post, match.company))

    candidates: list[RawCandidate] = []
    for _comp_key, items in grouped.items():
        # Sort newest first (undated last) and anchor burst window on newest posting date (or ref).
        items.sort(key=lambda x: (1 if x[0] else 0, x[0].isoformat() if x[0] else ""), reverse=True)
        newest_date = items[0][0]
        anchor = newest_date or ref
        burst: list[tuple[date | None, JobPosting, Any]] = []
        for pub_d, post, comp in items:
            if pub_d is None or abs((anchor - pub_d).days) <= burst_window_days:
                burst.append((pub_d, post, comp))

        comp = burst[0][2]
        lead_post = burst[0][1]
        unique_titles = list(dict.fromkeys(_sanitize_job_text(p.title) for _, p, _ in burst if p.title))
        shown_titles = ", ".join(unique_titles[:6])
        if len(unique_titles) > 6:
            shown_titles += f" (+{len(unique_titles) - 6} more)"
        count = len(unique_titles)
        role_word = "role" if count == 1 else "roles"
        title = _sanitize_job_text(f"{comp.company_name}: Hiring {count} industrial/procurement {role_word}: {shown_titles}")
        summary_parts = [f"Hiring {count} industrial/procurement {role_word}: {shown_titles}."]
        if lead_post.location:
            summary_parts.append(f"Location: {_sanitize_job_text(lead_post.location)}.")
        text = _sanitize_job_text(" ".join(summary_parts))

        candidates.append(RawCandidate(
            company=comp,
            url=lead_post.url,
            title=title[:260],
            text=text[:600],
            source=source,
            source_kind="feed_jobs",
            published_text=newest_date.isoformat() if newest_date else None,
            published_date=newest_date.isoformat() if newest_date else None,
            default_signal_type="hiring",
            role_hint="employer",
        ))
    return candidates
