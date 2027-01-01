"""Polite web page fetcher + structured extractor (JSON-LD, OpenGraph, tel:/mailto:)."""

import html as htmllib
import json
import re
import time
from dataclasses import dataclass, field
from threading import Lock, local
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser

import requests

from agents.enricher.integrations.browser import render_website
from agents.enricher.integrations.transport import metrics, public_session
from agents.enricher.rules.normalize import (
    extract_contacts_from_text,
    normalize_domain,
    normalize_email,
    normalize_phone,
)
from agents.enricher.rules.sources import is_official_candidate
from agents.enricher.rules.urls import registered, resolve

JSON_LD_RE = re.compile(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.I | re.S)
META_RE = re.compile(r"<meta[^>]+>", re.I)
ATTR_RE = re.compile(r'([a-zA-Z0-9_:-]+)\s*=\s*["\']([^"\']*)["\']')
TAG_STRIP_RE = re.compile(r"<(script|style|noscript)[^>]*>.*?</\1>", re.I | re.S)
HTML_TAG_RE = re.compile(r"<[^>]+>")
TEL_RE = re.compile(r'href=["\']tel:\s*([^"\']+)["\']', re.I)
MAILTO_RE = re.compile(r'href=["\']mailto:\s*([^"\'?]+)', re.I)
LINK_RE = re.compile(r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', re.I | re.S)
CONTACT_HINT_RE = re.compile(r"contact|about|who-we-are|company|اتصل|تواصل|من-نحن|من نحن|عن الشركة", re.I)
LOGIN_MARKERS = ("/login", "checkpoint", "login_required")
SCRIPT_RE = re.compile(r"<script\b(?![^>]*application/ld\+json)", re.I)
WALL_RE = re.compile(
    r"captcha|verify you are human|access denied|just a moment|sign in to continue|log in to continue"
    r"|تسجيل الدخول|التحقق من أنك إنسان",
    re.I,
)
PASSWORD_RE = re.compile(r"""<input\b[^>]*\btype\s*=\s*['"]?password\b""", re.I)


@dataclass
class FetchedPage:
    url: str
    final_url: str
    status: int
    html: str = ""
    text: str = ""
    meta: dict[str, str] = field(default_factory=dict)
    structured: dict[str, str] = field(default_factory=dict)
    contact_links: list[str] = field(default_factory=list)
    error: str | None = None
    blocked: bool = False
    browser_outcome: str | None = None
    redirect_chain: list[str] = field(default_factory=list)
    timings: dict = field(default_factory=dict)


def _needs_render(page: FetchedPage, country: str | None) -> bool:
    """Only spend a browser navigation on a JavaScript shell with no useful contact evidence."""
    if len(page.text) >= 180 or page.contact_links or not SCRIPT_RE.search(page.html):
        return False
    if WALL_RE.search(page.text) or PASSWORD_RE.search(page.html):
        return False
    if page.structured.keys() & {"phone", "email", "address"}:
        return False
    return not (extract_contacts_from_text(page.text, country=country).keys() & {"phone", "email"})


def _parse_meta(raw_html: str) -> dict[str, str]:
    meta: dict[str, str] = {}
    for tag in META_RE.findall(raw_html):
        attrs = {k.lower(): htmllib.unescape(v).strip() for k, v in ATTR_RE.findall(tag)}
        key = attrs.get("property") or attrs.get("name")
        content = attrs.get("content")
        if key and content and key.lower() not in meta:
            meta[key.lower()] = content
    return meta


def _extract_text(raw_html: str, max_chars: int = 8000) -> str:
    cleaned = TAG_STRIP_RE.sub(" ", raw_html)
    cleaned = HTML_TAG_RE.sub("\n", cleaned)
    cleaned = htmllib.unescape(cleaned)
    lines = []
    for line in cleaned.splitlines():
        line = "".join(ch for ch in line if ch.isprintable()).strip()
        if len(line) > 3:
            lines.append(line)
    return "\n".join(lines)[:max_chars]


def _walk_jsonld(node):
    if isinstance(node, list):
        for item in node:
            yield from _walk_jsonld(item)
    elif isinstance(node, dict):
        yield node
        for k in ("@graph", "mainEntity", "publisher", "provider"):
            if k in node:
                yield from _walk_jsonld(node[k])


def extract_structured(
    raw_html: str, url: str, country: str | None = None
) -> tuple[dict[str, str], dict[str, str], list[str]]:
    """Extract schema.org JSON-LD, OpenGraph, tel:/mailto: links, and about/contact links."""
    meta = _parse_meta(raw_html)
    out: dict[str, str] = {}

    for block in JSON_LD_RE.findall(raw_html):
        raw = block.strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        for obj in _walk_jsonld(data):
            raw_type = obj.get("@type")
            types = [
                t.lower()
                for t in (raw_type if isinstance(raw_type, list) else [raw_type])
                if isinstance(t, str)
            ]
            if not types or "person" in types:
                continue
            if (
                any(
                    t in ("organization", "corporation", "localbusiness", "store", "professionalservice")
                    for t in types
                )
                or obj.get("telephone")
                or obj.get("address")
            ):
                if not out.get("company_name") and isinstance(obj.get("name"), str):
                    out["company_name"] = htmllib.unescape(obj["name"]).strip()
                if not out.get("description") and isinstance(obj.get("description"), str):
                    out["description"] = htmllib.unescape(obj["description"]).strip()
                if not out.get("phone") and isinstance(obj.get("telephone"), str):
                    phone = normalize_phone(obj["telephone"], country=country)
                    if phone:
                        out["phone"] = phone
                if not out.get("email") and isinstance(obj.get("email"), str):
                    email = normalize_email(obj["email"])
                    if email:
                        out["email"] = email
                addr = obj.get("address")
                if isinstance(addr, dict):
                    if not out.get("city") and isinstance(addr.get("addressLocality"), str):
                        out["city"] = htmllib.unescape(addr["addressLocality"]).strip()
                    parts = [
                        addr.get("streetAddress"),
                        addr.get("addressLocality"),
                        addr.get("addressRegion"),
                    ]
                    joined = ", ".join(str(p).strip() for p in parts if p)
                    if joined and not out.get("address"):
                        out["address"] = joined
                elif isinstance(addr, str) and not out.get("address"):
                    out["address"] = htmllib.unescape(addr).strip()

    if not out.get("phone"):
        for match in TEL_RE.findall(raw_html):
            phone = normalize_phone(match, country=country)
            if phone:
                out["phone"] = phone
                break

    if not out.get("email"):
        for match in MAILTO_RE.findall(raw_html):
            email = normalize_email(match)
            if email:
                out["email"] = email
                break

    if not out.get("description"):
        og_desc = meta.get("og:description") or meta.get("description")
        if og_desc and len(og_desc) >= 20:
            out["description"] = og_desc

    title = re.search(r"<title[^>]*>([^<]+)</title>", raw_html, re.I)
    if title:
        meta["title"] = htmllib.unescape(title[1]).strip()
    for tag in re.findall(r"<link\b[^>]+>", raw_html, re.I):
        attrs = dict(ATTR_RE.findall(tag))
        if attrs.get("rel") == "canonical":
            canonical = resolve(attrs.get("href"), url)
            if canonical.canonical_url and normalize_domain(canonical.canonical_url) == normalize_domain(url):
                meta["canonical"] = canonical.canonical_url
    base_domain = normalize_domain(url)
    contact_links: list[str] = []
    seen: set[str] = set()
    for href, label in LINK_RE.findall(raw_html):
        if href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        full = resolve(href, url).canonical_url
        if not full:
            continue
        if urlparse(full).hostname in {"wa.me", "api.whatsapp.com", "whatsapp.com"}:
            match = re.search(r"(?:wa\.me/|phone=)\+?(\d{8,15})", full)
            if match and (number := normalize_phone("+" + match[1], country=country)):
                out.setdefault("phone", number)
        if base_domain and base_domain.endswith("facebook.com") and is_official_candidate(full):
            meta.setdefault("outbound", full)
        if normalize_domain(full) != base_domain:
            continue
        if full in seen or full.rstrip("/") == url.rstrip("/"):
            continue
        label_text = HTML_TAG_RE.sub("", label)
        if CONTACT_HINT_RE.search(full) or CONTACT_HINT_RE.search(label_text):
            seen.add(full)
            contact_links.append(full)
            if len(contact_links) >= 4:
                break

    return meta, out, contact_links


class PoliteFetcher:
    """Honest HTTP fetcher respecting robots.txt and per-domain politeness delay."""

    def __init__(
        self,
        user_agent: str = "JusoorEnricher/1.0",
        timeout: int = 15,
        site_delay_seconds: float = 2.0,
        max_bytes: int = 1_500_000,
        render_websites: bool = False,
        max_browser_visits: int = 1,
    ):
        self.user_agent = user_agent
        self._local = local()
        self._domains = {}
        self._guard = Lock()
        self.timeout = timeout
        self.site_delay_seconds = site_delay_seconds
        self.max_bytes = max_bytes
        self.render_websites = render_websites
        self.max_browser_visits = max(0, max_browser_visits)
        self._last_hit: dict[str, float] = {}
        self._robots: dict[str, RobotFileParser | None] = {}

    def start_job(self):
        self._local.browser_remaining = self.max_browser_visits

    @property
    def http(self) -> requests.Session:
        if not hasattr(self._local, "http"):
            self._local.http = public_session()
        return self._local.http

    def _allowed_by_robots(self, url: str) -> bool:
        parsed = urlparse(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        if origin not in self._robots:
            rp = RobotFileParser()
            try:
                self.http.cookies.clear()
                resp = self.http.get(
                    f"{origin}/robots.txt",
                    headers={"User-Agent": self.user_agent},
                    timeout=min(5, self.timeout),
                    allow_redirects=False,
                )
                if resp.status_code == 200:
                    rp.parse(resp.text.splitlines())
                    self._robots[origin] = rp
                elif resp.status_code in (404, 410):
                    self._robots[origin] = None
                else:
                    return False
            except requests.RequestException:
                return False
        rp = self._robots[origin]
        return True if rp is None else rp.can_fetch(self.user_agent, url)

    def fetch(self, url: str, *, country: str | None = None, check_robots: bool = True) -> FetchedPage:
        metrics.attempts = metrics.dns_ms = metrics.headers_ms = 0
        chain = []
        target = url
        for _ in range(6):
            domain = normalize_domain(target) or urlparse(target).netloc
            with self._guard:
                lock = self._domains.setdefault(registered(domain) or domain, Lock())
            with lock:
                page = self._fetch(domain, target, country, check_robots)
            chain.append(target)
            if not isinstance(page, FetchedPage):
                return page
            if page.error != "redirect":
                page.url, page.redirect_chain = url, chain
                page.timings.update(
                    http_attempts=metrics.attempts,
                    dns_ms=round(metrics.dns_ms, 3),
                    headers_ms=round(metrics.headers_ms, 3),
                )
                return page
            target = page.final_url
            if not target or target in chain:
                break
        return FetchedPage(
            url, url, 0, error="unsafe_or_looping_redirect", blocked=True, redirect_chain=chain
        )

    def _pace(self, domain: str) -> None:
        last = self._last_hit.get(domain, 0.0)
        wait = self.site_delay_seconds - (time.monotonic() - last)
        if wait > 0:
            time.sleep(wait)
        self._last_hit[domain] = time.monotonic()

    def _fetch(self, domain: str, url: str, country: str | None, check_robots: bool) -> FetchedPage:
        if check_robots and not self._allowed_by_robots(url):
            return FetchedPage(
                url=url, final_url=url, status=0, blocked=True, error="disallowed by robots.txt"
            )

        self._pace(registered(domain) or domain)
        try:
            self.http.cookies.clear()
            resp = self.http.get(
                url,
                headers={"User-Agent": self.user_agent, "Accept-Language": "en,ar;q=0.8"},
                timeout=self.timeout,
                allow_redirects=False,
                stream=True,
            )
            if getattr(resp, "raw", None) is not None:
                try:
                    body = bytearray()
                    for block in resp.iter_content(16384):
                        body.extend(block)
                        if len(body) > self.max_bytes:
                            break
                    resp._content = bytes(body)
                    resp._content_consumed = True
                finally:
                    resp.close()
        except requests.RequestException as exc:
            return FetchedPage(url=url, final_url=url, status=0, error=f"{type(exc).__name__}: {exc}")

        if resp.is_redirect:
            target = resolve(resp.headers.get("Location"), url).canonical_url
            return FetchedPage(url, target, resp.status_code, error="redirect")
        if resp.status_code in (401, 403, 429) or any(m in resp.url.lower() for m in LOGIN_MARKERS):
            return FetchedPage(
                url=url, final_url=resp.url, status=resp.status_code, blocked=True, error="blocked_or_login"
            )
        if resp.status_code != 200:
            return FetchedPage(
                url=url, final_url=resp.url, status=resp.status_code, error=f"http_{resp.status_code}"
            )

        # Fix mojibake when servers serve UTF-8 without a charset header (e.g. Arabic sites)
        content_type = (resp.headers.get("Content-Type") or "").lower()
        if "charset=" not in content_type:
            resp.encoding = "utf-8"

        raw_html = resp.text[: self.max_bytes]
        parsed_at = time.monotonic()
        page = self._parse(url, resp.url, raw_html, country)
        page.timings["parse_ms"] = round((time.monotonic() - parsed_at) * 1000, 3)
        if (
            not self.render_websites
            or registered(domain) == "facebook.com"
            or not check_robots
            or "html" not in content_type
        ):
            return page
        if len(resp.content) > self.max_bytes or not _needs_render(page, country):
            return page
        if normalize_domain(resp.url) != domain or not is_official_candidate(resp.url):
            return page
        if not self._allowed_by_robots(resp.url):
            return page

        remaining = getattr(self._local, "browser_remaining", self.max_browser_visits)
        if remaining <= 0:
            return page
        self._local.browser_remaining = remaining - 1
        self._pace(registered(domain) or domain)
        browser_start = time.monotonic()
        try:
            html = render_website(
                resp.url, user_agent=self.user_agent, timeout=self.timeout, max_bytes=self.max_bytes
            )
            if html and not PASSWORD_RE.search(html):
                rendered = self._parse(url, resp.url, html, country)
                if (
                    not WALL_RE.search(rendered.text)
                    and rendered.text
                    and (
                        len(rendered.text) > len(page.text)
                        or rendered.contact_links
                        or rendered.structured.keys() - page.structured.keys()
                    )
                ):
                    rendered.browser_outcome = "rendered"
                    rendered.structured = {**page.structured, **rendered.structured}
                    rendered.meta = {**page.meta, **rendered.meta}
                    rendered.timings.update(
                        page.timings, browser_ms=round(1000 * (time.monotonic() - browser_start), 3)
                    )
                    return rendered
            page.browser_outcome = "no_improvement"
        except Exception as exc:
            # A missing browser or failed navigation must not discard usable HTTP evidence.
            page.browser_outcome = f"error:{type(exc).__name__}"
        page.timings["browser_ms"] = round(1000 * (time.monotonic() - browser_start), 3)
        return page

    @staticmethod
    def _parse(url: str, final_url: str, raw_html: str, country: str | None) -> FetchedPage:
        meta, structured, links = extract_structured(raw_html, final_url, country=country)
        return FetchedPage(
            url=url,
            final_url=final_url,
            status=200,
            html=raw_html,
            text=_extract_text(raw_html),
            meta=meta,
            structured=structured,
            contact_links=links,
        )
