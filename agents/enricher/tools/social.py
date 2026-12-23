"""Isolated Facebook social lookup tool with circuit breaker (ported from user's Colab notebook)."""

import re
import time
from dataclasses import dataclass, field

from agents.enricher.identity import score_name_similarity
from agents.enricher.tools.fetcher import PoliteFetcher
from agents.enricher.tools.search import SearxngSearchTool

SKIP_FB_PATHS = re.compile(r"/(posts|groups|events|videos|photos|reel|watch|marketplace)([/?]|$)", re.I)


@dataclass
class SocialCandidate:
    url: str
    title: str
    snippet: str
    score: float


@dataclass
class SocialLookupResult:
    platform: str = "facebook"
    url: str | None = None
    text: str = ""
    snippet: str = ""
    match_confidence: str = ""
    candidates: list[SocialCandidate] = field(default_factory=list)
    skipped_reason: str | None = None


class CircuitBreaker:
    """Trips after repeated login walls / blocks so social failures never stall the worker."""

    def __init__(self, threshold: int = 3, cooldown_seconds: float = 300.0):
        self.threshold = threshold
        self.cooldown_seconds = cooldown_seconds
        self.failures = 0
        self.opened_at: float | None = None

    def is_open(self) -> bool:
        if self.opened_at is None:
            return False
        if (time.monotonic() - self.opened_at) >= self.cooldown_seconds:
            self.opened_at = None
            self.failures = 0
            return False
        return True

    def record_success(self) -> None:
        self.failures = 0
        self.opened_at = None

    def record_failure(self) -> None:
        self.failures += 1
        if self.failures >= self.threshold:
            self.opened_at = time.monotonic()


class FacebookLookupTool:
    """Finds and reads public Facebook business pages (no login/CAPTCHA bypass)."""

    def __init__(
        self,
        search_tool: SearxngSearchTool,
        fetcher: PoliteFetcher,
        *,
        enabled: bool = True,
        circuit_threshold: int = 3,
        cooldown_seconds: float = 300.0,
        use_stealthy: bool = False,
        judge_fn=None,
    ):
        self.search_tool = search_tool
        self.fetcher = fetcher
        self.enabled = enabled
        self.use_stealthy = use_stealthy
        self.judge_fn = judge_fn
        self.breaker = CircuitBreaker(threshold=circuit_threshold, cooldown_seconds=cooldown_seconds)

    def find_candidates(self, company_name: str, city: str | None = None) -> tuple[list[SocialCandidate], list[str]]:
        """Search EN (quoted + unquoted) + AR Facebook queries, filter noise paths, return top 3 scored candidates."""
        found: dict[str, SocialCandidate] = {}
        queries_used: list[str] = []
        hint = f" {city}" if city else ""
        queries = [
            f'"{company_name}"{hint} facebook',
            f"{company_name} facebook",
            f"{company_name} فيسبوك",
        ]
        for q in queries:
            queries_used.append(q)
            resp = self.search_tool.search(q)
            if resp.unavailable:
                break
            for hit in resp.hits:
                url = hit.url
                if "facebook.com/" not in url.lower() or SKIP_FB_PATHS.search(url):
                    continue
                title = hit.title.split("|")[0].strip()
                score = score_name_similarity(company_name, title)
                prev = found.get(url)
                if prev is None or score > prev.score:
                    found[url] = SocialCandidate(url=url, title=title, snippet=hit.snippet, score=score)
        top = sorted(found.values(), key=lambda c: c.score, reverse=True)[:3]
        return top, queries_used

    def fetch_page_text(self, url: str) -> tuple[str, str | None]:
        """Fetch public FB page metadata & text; bail out cleanly on /login or blocks."""
        if self.use_stealthy:
            try:
                import asyncio
                from scrapling.fetchers import StealthyFetcher

                async def _grab() -> str:
                    page = await StealthyFetcher.async_fetch(url, headless=True, network_idle=True)
                    if page.status != 200 or "/login" in page.url:
                        return ""
                    meta = [
                        page.css(f'meta[property="{p}"]::attr(content)').get()
                        for p in ("og:title", "og:description")
                    ]
                    body = page.get_all_text(ignore_tags=("script", "style"))
                    raw = "\n".join([m for m in meta if m] + [str(body)])
                    lines = ["".join(ch for ch in ln if ch.isprintable()).strip() for ln in raw.splitlines()]
                    return "\n".join(ln for ln in lines if len(ln) > 3)[:4000]

                text = asyncio.run(_grab())
                if not text:
                    self.breaker.record_failure()
                    return "", "login_wall_or_blocked"
                self.breaker.record_success()
                return text, None
            except Exception as exc:
                self.breaker.record_failure()
                return "", f"stealthy_error: {type(exc).__name__}"

        page = self.fetcher.fetch(url, check_robots=False)
        if page.blocked or not page.text:
            self.breaker.record_failure()
            return "", page.error or "login_wall_or_blocked"
        self.breaker.record_success()
        header = [v for v in (page.meta.get("og:title"), page.meta.get("og:description")) if v]
        combined = "\n".join(header + [page.text])
        return combined[:4000], None

    def lookup(
        self,
        company_name: str,
        country: str = "",
        city: str | None = None,
        *,
        url_override: str | None = None,
    ) -> tuple[SocialLookupResult, list[str]]:
        if not self.enabled:
            return SocialLookupResult(skipped_reason="social_disabled"), []
        if self.breaker.is_open():
            return SocialLookupResult(skipped_reason="circuit_open"), []

        queries_used: list[str] = []
        chosen_snippet = ""
        match_conf = ""
        if url_override:
            target = url_override
            cands: list[SocialCandidate] = []
        else:
            cands, queries_used = self.find_candidates(company_name, city=city)
            if not cands:
                return SocialLookupResult(candidates=[], skipped_reason="no_candidates"), queries_used
            if self.judge_fn is not None:
                cand_dicts = [
                    {"url": c.url, "title": c.title, "snippet": c.snippet, "score": round(c.score)}
                    for c in cands
                ]
                pick = self.judge_fn(company_name, country, city, cand_dicts)
                picked_url = (pick or {}).get("url")
                matched = next((c for c in cands if c.url == picked_url), None)
                if matched is None:
                    return SocialLookupResult(candidates=cands, skipped_reason="no_confident_match"), queries_used
                target = matched.url
                chosen_snippet = matched.snippet
                match_conf = str((pick or {}).get("confidence") or "")
            else:
                if cands[0].score < 60.0:
                    return SocialLookupResult(candidates=cands, skipped_reason="low_similarity"), queries_used
                target = cands[0].url
                chosen_snippet = cands[0].snippet

        text, err = self.fetch_page_text(target)
        if err:
            return (
                SocialLookupResult(
                    url=target,
                    snippet=chosen_snippet,
                    match_confidence=match_conf,
                    candidates=cands,
                    skipped_reason=err,
                ),
                queries_used,
            )
        return (
            SocialLookupResult(
                url=target,
                text=text,
                snippet=chosen_snippet,
                match_confidence=match_conf,
                candidates=cands,
            ),
            queries_used,
        )
