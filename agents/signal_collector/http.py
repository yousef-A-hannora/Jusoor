"""Polite HTTP client for Jusoor's 24/7 signal collector (robots.txt, per-host pacing, non-bypass)."""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
import ssl
import time
import urllib.error
import urllib.request
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

from agents.scorer.evidence import extract_domain
from shared.url_safety import fetch as safe_fetch

logger = logging.getLogger("jusoor.signal_collector.http")

FetchOutcome = Literal["ok", "not_modified", "bot_blocked", "tls_error", "timeout", "dead", "robots_denied"]

USER_AGENT = "JusoorSignalCollector/1.0"
DEFAULT_MIN_DELAY = 2.0
DEFAULT_TIMEOUT = 12.0
DEFAULT_MAX_BYTES = 1_500_000
DEFAULT_CACHE_MAX = 2_000

_CHALLENGE_PATTERNS = re.compile(
    r"(verify your access|verifying you are human|checking your browser|just a moment|"
    r"access denied|attention required|security check|ddos protection|are you a robot|"
    r"bot verification|cf-browser-verification|captcha)",
    re.IGNORECASE,
)
_CHARSET_RE = re.compile(r"charset\s*=\s*[\"']?([A-Za-z0-9._\-]+)", re.IGNORECASE)
_META_CHARSET_RE = re.compile(
    rb"<meta[^>]+charset\s*=\s*[\"']?\s*([A-Za-z0-9._\-]+)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class FetchResult:
    url: str
    final_url: str
    status: int
    outcome: FetchOutcome
    text: str = ""
    content_type: str = ""
    etag: str | None = None
    last_modified: str | None = None
    error: str = ""


def build_ssl_context() -> ssl.SSLContext:
    """Use certifi CA bundle when available so valid HTTPS chains work reliably on Windows."""
    try:
        import certifi  # type: ignore[import-not-found]
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def _decode_body(raw: bytes, content_type: str = "", hint_encoding: str | None = None) -> str:
    """Decode HTTP bytes respecting Content-Type / HTML meta charset (e.g. utf-8, windows-1256)."""
    if not raw:
        return ""
    candidates: list[str] = []
    if content_type:
        m = _CHARSET_RE.search(content_type)
        if m:
            candidates.append(m.group(1).strip())
    if hint_encoding:
        candidates.append(hint_encoding.strip())
    if not candidates:
        m_meta = _META_CHARSET_RE.search(raw[:4096])
        if m_meta:
            try:
                candidates.append(m_meta.group(1).decode("ascii", errors="ignore").strip())
            except Exception:
                pass
    candidates.append("utf-8")
    for enc in candidates:
        if not enc:
            continue
        try:
            return raw.decode(enc, errors="replace")
        except LookupError:
            continue
    return raw.decode("utf-8", errors="replace")


def looks_like_challenge(status: int, text: str) -> bool:
    """True when a page is a WAF/CAPTCHA/bot challenge rather than real content."""
    if status in (401, 403, 429):
        return True
    if not text:
        return False
    head = text[:20_000]
    title_match = re.search(r"<title[^>]*>(.*?)</title>", head, re.IGNORECASE | re.DOTALL)
    if title_match and _CHALLENGE_PATTERNS.search(title_match.group(1)):
        return True
    if status == 503 and _CHALLENGE_PATTERNS.search(head):
        return True
    return False


def classify_error(exc: Exception) -> FetchOutcome:
    name = type(exc).__name__.lower()
    msg = str(exc or "").lower()
    if isinstance(exc, ssl.SSLError) or "ssl" in name or "certificate" in msg or "tls" in msg:
        return "tls_error"
    if isinstance(exc, TimeoutError) or "timeout" in name or "timed out" in msg:
        return "timeout"
    return "dead"


def _lru_put(store: OrderedDict[str, Any], key: str, value: Any, max_entries: int) -> None:
    if key in store:
        store.move_to_end(key)
    store[key] = value
    while len(store) > max_entries:
        store.popitem(last=False)


class PoliteFetcher:
    """Honest fetcher enforcing User-Agent, robots.txt, crawl-delay >= 2s/host, and non-bypass blocking."""

    def __init__(
        self,
        *,
        user_agent: str = USER_AGENT,
        min_delay: float = DEFAULT_MIN_DELAY,
        timeout: float = DEFAULT_TIMEOUT,
        max_bytes: int = DEFAULT_MAX_BYTES,
        robots_ttl: float = 3600.0,
        cache_max: int = DEFAULT_CACHE_MAX,
        is_blocked_cb: Callable[[str], bool | Awaitable[bool]] | None = None,
        on_blocked_cb: Callable[[str, str, int, str], Any] | None = None,
        transport: Callable[[str, dict[str, str], float], FetchResult] | None = None,
    ):
        self.user_agent = user_agent
        self.min_delay = max(0.0, float(min_delay))
        self.timeout = float(timeout)
        self.max_bytes = int(max_bytes)
        self.robots_ttl = float(robots_ttl)
        self._cache_max = max(32, int(cache_max))
        self._is_blocked_cb = is_blocked_cb
        self._on_blocked_cb = on_blocked_cb
        self._transport = transport
        self._ssl_ctx = build_ssl_context()
        self._robots: OrderedDict[str, tuple[float, RobotFileParser | None, float]] = OrderedDict()
        self._robots_locks: OrderedDict[str, asyncio.Lock] = OrderedDict()
        self._host_next_at: OrderedDict[str, float] = OrderedDict()
        self._blocked_hosts: OrderedDict[str, None] = OrderedDict()
        self._lock = asyncio.Lock()

    @staticmethod
    def _origin_and_domain(url: str) -> tuple[str, str]:
        parsed = urlparse(url)
        raw_host = (parsed.hostname or "").lower()
        domain = extract_domain(url) or raw_host.removeprefix("www.")
        origin = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
        return origin, domain

    def _remember_blocked(self, domain: str) -> None:
        if domain:
            _lru_put(self._blocked_hosts, domain, None, self._cache_max * 2)

    async def _get_origin_lock(self, origin: str) -> asyncio.Lock:
        async with self._lock:
            existing = self._robots_locks.get(origin)
            if existing is not None:
                self._robots_locks.move_to_end(origin)
                return existing
            lock = asyncio.Lock()
            self._robots_locks[origin] = lock
            if len(self._robots_locks) > self._cache_max:
                for k in list(self._robots_locks.keys()):
                    if len(self._robots_locks) <= self._cache_max:
                        break
                    if not self._robots_locks[k].locked():
                        del self._robots_locks[k]
            return lock

    def _raw_http_get(self, url: str, headers: dict[str, str], timeout: float) -> FetchResult:
        if self._transport is not None:
            return self._transport(url, headers, timeout)
        def reject_blocked_redirect(target: str) -> None:
            host = extract_domain(target)
            if host and host in self._blocked_hosts:
                raise ValueError("redirect_to_blocked_site")
        try:
            response = safe_fetch(
                url, headers=headers, timeout=timeout, max_bytes=self.max_bytes,
                max_redirects=5, redirect_validator=reject_blocked_redirect,
            )
            final, code = response.url, response.status
            ctype = response.headers.get("content-type", "")
            etag, last_mod = response.headers.get("etag"), response.headers.get("last-modified")
            if code == 304:
                return FetchResult(url=url, final_url=final, status=304, outcome="not_modified", etag=etag, last_modified=last_mod)
            media = ctype.split(";", 1)[0].strip().lower()
            if code < 400 and not (media.startswith("text/") or media.startswith("application/") or media == ""):
                return FetchResult(url=url, final_url=final, status=code, outcome="dead", error="unexpected_content_type")
            text = _decode_body(response.body, ctype)
            if code in (401, 403, 429) or looks_like_challenge(code, text):
                return FetchResult(url=url, final_url=final, status=code, outcome="bot_blocked", error=f"http_{code}_or_challenge")
            if 200 <= code < 400:
                return FetchResult(url=url, final_url=final, status=code, outcome="ok", text=text, content_type=ctype, etag=etag, last_modified=last_mod)
            return FetchResult(url=url, final_url=final, status=code, outcome="dead", error=f"http_{code}")
        except Exception as exc:
            return FetchResult(url=url, final_url=url, status=0, outcome=classify_error(exc), error=f"{type(exc).__name__}: {str(exc)[:140]}")

    async def _robots_check(self, url: str, origin: str) -> tuple[bool, float]:
        now = time.monotonic()
        cached = self._robots.get(origin)
        if cached and now < cached[0]:
            self._robots.move_to_end(origin)
            parser, delay = cached[1], cached[2]
            return (parser.can_fetch(self.user_agent, url) if parser else True), delay

        origin_lock = await self._get_origin_lock(origin)
        async with origin_lock:
            now = time.monotonic()
            cached = self._robots.get(origin)
            if cached and now < cached[0]:
                self._robots.move_to_end(origin)
                parser, delay = cached[1], cached[2]
                return (parser.can_fetch(self.user_agent, url) if parser else True), delay

            robots_url = origin.rstrip("/") + "/robots.txt"
            res = await asyncio.to_thread(
                self._raw_http_get, robots_url, {"User-Agent": self.user_agent}, min(self.timeout, 6.0)
            )
            parser = None
            delay = self.min_delay
            if res.outcome == "ok" and res.text:
                parser = RobotFileParser()
                parser.parse(res.text.splitlines())
                try:
                    cd = parser.crawl_delay(self.user_agent) or parser.crawl_delay("*")
                    if cd is not None:
                        delay = max(self.min_delay, float(cd))
                except Exception:
                    pass
            elif res.outcome == "bot_blocked":
                # Respect blocks strictly: if robots itself denies access, treat conservatively.
                parser = RobotFileParser()
                parser.parse(["User-agent: *", "Disallow: /"])
            _lru_put(self._robots, origin, (time.monotonic() + self.robots_ttl, parser, delay), self._cache_max)
            allowed = parser.can_fetch(self.user_agent, url) if parser else True
            return allowed, delay

    async def fetch(
        self,
        url: str,
        *,
        etag: str | None = None,
        last_modified: str | None = None,
        respect_robots: bool = True,
    ) -> FetchResult:
        url = (url or "").strip()
        parsed = urlparse(url)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
            return FetchResult(url=url, final_url=url, status=0, outcome="dead", error="invalid_url")

        origin, domain = self._origin_and_domain(url)
        is_blocked = domain in self._blocked_hosts
        if not is_blocked and self._is_blocked_cb is not None:
            try:
                chk = self._is_blocked_cb(domain)
                if inspect.isawaitable(chk):
                    chk = await chk
                is_blocked = bool(chk)
            except Exception as exc:
                logger.warning("is_blocked_cb failed for %s: %s", domain, exc)
                is_blocked = False
        if is_blocked:
            self._remember_blocked(domain)
            return FetchResult(url=url, final_url=url, status=0, outcome="bot_blocked", error="site_in_blocked_list")

        delay = self.min_delay
        if respect_robots:
            allowed, delay = await self._robots_check(url, origin)
            if not allowed:
                return FetchResult(url=url, final_url=url, status=0, outcome="robots_denied", error="disallowed_by_robots_txt")

        if delay > 0:
            async with self._lock:
                now = time.monotonic()
                wait_until = self._host_next_at.get(domain, 0.0)
                wait_s = max(0.0, wait_until - now)
                _lru_put(self._host_next_at, domain, max(now, wait_until) + delay, self._cache_max)
            if wait_s > 0:
                await asyncio.sleep(wait_s)

        headers = {
            "User-Agent": self.user_agent,
            "Accept": "text/html,application/xml,application/rss+xml,application/atom+xml,text/plain;q=0.9,*/*;q=0.5",
        }
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified

        result = await asyncio.to_thread(self._raw_http_get, url, headers, self.timeout)
        if result.outcome == "bot_blocked":
            self._remember_blocked(domain)
            final_dom = extract_domain(result.final_url) if result.final_url else None
            if final_dom and final_dom != domain:
                self._remember_blocked(final_dom)
            if self._on_blocked_cb is not None:
                try:
                    cb_res = self._on_blocked_cb(domain, url, result.status, result.error or "bot_blocked")
                    if inspect.isawaitable(cb_res):
                        await cb_res
                except Exception as exc:
                    logger.warning("on_blocked_cb failed for %s: %s", domain, exc)
        return result
