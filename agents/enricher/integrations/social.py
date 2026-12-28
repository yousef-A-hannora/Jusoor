"""Isolated Facebook social lookup tool with circuit breaker (ported from user's Colab notebook)."""

import re
import time
from threading import Lock
from dataclasses import dataclass, field

from agents.enricher.integrations.fetcher import PoliteFetcher
from agents.enricher.integrations.search import SearchHit, SearxngSearchTool
from agents.enricher.rules.identity import score_name_similarity

SKIP_FB_PATHS = re.compile(r"/(posts|groups|events|videos|photos|reel|watch|marketplace)([/?]|$)", re.I)

COMMON_EN_TO_AR: dict[str, str] = {
    "style": "ستايل", "store": "ستور", "shop": "شوب", "group": "جروب", "clean": "كلين",
    "coffee": "كوفي", "cafe": "كافيه", "pharmacy": "صيدلية", "restaurant": "مطعم",
    "center": "سنتر", "fashion": "فاشون", "trading": "تريدنج", "tech": "تك", "pack": "باك",
    "food": "فود", "auto": "اوتو", "motors": "موتورز", "design": "ديزاين", "designs": "ديزاينز",
    "clinic": "كلينك", "academy": "اكاديمية", "beauty": "بيوتي", "home": "هوم", "house": "هاوس",
    "market": "ماركت", "studio": "استوديو", "bakery": "مخبز", "sweets": "حلويات", "ice": "ايس",
    "cream": "كريم", "pool": "بول", "pools": "بولز", "carpentry": "نجارة", "tour": "تور",
    "tours": "تورز", "travel": "ترافل", "garden": "جاردن", "mail": "ميل", "hotel": "فندق",
    "kids": "كيدز", "first": "فيرست", "expo": "اكسبو", "global": "جلوبال", "smart": "سمارت",
    "pure": "بيور", "dental": "اسنان", "medical": "طبي", "car": "كار", "cars": "كارز",
    "plus": "بلس", "pro": "برو", "new": "نيو", "star": "ستار", "golden": "جولدن",
    "royal": "رويال", "modern": "مودرن", "express": "اكسبريس", "media": "ميديا",
}

DIGRAPH_TO_AR = (("sh", "ش"), ("ch", "تش"), ("th", "ث"), ("ph", "ف"), ("kh", "خ"), ("gh", "غ"), ("ee", "ي"), ("oo", "و"))
CHAR_TO_AR = {
    "a": "ا", "b": "ب", "c": "ك", "d": "د", "e": "ي", "f": "ف", "g": "ج", "h": "ه",
    "i": "ي", "j": "ج", "k": "ك", "l": "ل", "m": "م", "n": "ن", "o": "و", "p": "ب",
    "q": "ق", "r": "ر", "s": "س", "t": "ت", "u": "و", "v": "ف", "w": "و", "x": "كس",
    "y": "ي", "z": "ز",
}


def transliterate_en_to_ar(name: str) -> str | None:
    """Lightweight 0-token English -> Arabic transliteration for bilingual FB queries (e.g. 'Linaa Style' -> 'لينا ستايل')."""
    if not name or re.search(r"[\u0600-\u06FF]", name):
        return None
    words = re.findall(r"[A-Za-z]+", name)
    if not words:
        return None
    out: list[str] = []
    for raw in words[:4]:
        low = raw.lower()
        if low in COMMON_EN_TO_AR:
            out.append(COMMON_EN_TO_AR[low])
            continue
        # Collapse double letters (e.g. linaa -> lina) and map phonetically
        w = re.sub(r"([a-z])\1+", r"\1", low)
        # Drop silent trailing 'e' on longer words
        if len(w) > 3 and w.endswith("e"):
            w = w[:-1]
        for dg, ar in DIGRAPH_TO_AR:
            w = w.replace(dg, ar)
        converted = "".join(CHAR_TO_AR.get(ch, ch) for ch in w)
        if converted:
            out.append(converted)
    return " ".join(out) if out else None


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
        self._page_lock = Lock()
        self.use_stealthy = use_stealthy
        self.judge_fn = judge_fn
        self.breaker = CircuitBreaker(threshold=circuit_threshold, cooldown_seconds=cooldown_seconds)

    def find_candidates(
        self,
        company_name: str,
        city: str | None = None,
        *,
        known: dict | None = None,
        max_queries: int | None = None,
        search_hits: list[SearchHit] | None = None,
    ) -> tuple[list[SocialCandidate], list[str]]:
        """Search Facebook using ALL known record fields (name, city, phone, spelling-folded variant)."""
        found: dict[str, SocialCandidate] = {}
        queries_used: list[str] = []
        hint = f" {city}" if city else ""
        known = known or {}

        query_name = re.split(r"\s*[|–—]\s*", company_name)[0].strip() or company_name
        queries: list[str] = [
            f'"{query_name}"{hint} facebook',
            f"{query_name} facebook",
            f"{query_name} فيسبوك",
        ]

        # Phone and domain are the strongest cross-language/transliteration keys when available
        phone = str(known.get("phone") or "").strip()
        if phone:
            digits = re.sub(r"\D", "", phone)
            local_tail = digits[-8:] if len(digits) >= 8 else digits
            if local_tail:
                queries.insert(0, f'site:facebook.com "{local_tail}"')

        domain = str(known.get("domain") or "").strip().lower()
        if domain:
            queries.insert(0, f'site:facebook.com "{domain}"')

        # Fold repeated Latin letters (e.g. Essawy -> Esawy) for a targeted site:facebook.com query
        folded = re.sub(r"([a-zA-Z])\1+", r"\1", query_name)
        if folded.lower() != query_name.lower():
            queries.append(f"site:facebook.com {folded}{hint}")
        elif city:
            queries.append(f"site:facebook.com {query_name} {city}")

        # Always add an Arabic query even when the DB name is English (e.g. "Linaa Style" -> "لينا ستايل الاسكندرية فيسبوك")
        ar_alias = transliterate_en_to_ar(query_name)
        if ar_alias:
            queries.append(f"{ar_alias}{hint} فيسبوك")

        for q in dict.fromkeys(queries):
            if max_queries is not None and len(queries_used) >= max_queries:
                break
            queries_used.append(q)
            resp = self.search_tool.search(q)
            if resp.unavailable:
                break
            if search_hits is not None:
                search_hits.extend(resp.hits)
            for hit in resp.hits:
                url = hit.url
                if "facebook.com/" not in url.lower() or SKIP_FB_PATHS.search(url):
                    continue
                title = hit.title.split("|")[0].strip()
                score = score_name_similarity(query_name, title)
                # Bonus when snippet/title echoes a known city or phone tail
                blob = f"{title} {hit.snippet}".lower()
                if city and city.lower() in blob:
                    score = min(100.0, score + 4.0)
                if phone:
                    tail = re.sub(r"\D", "", phone)[-8:]
                    if tail and tail in re.sub(r"\D", "", blob):
                        score = 100.0
                prev = found.get(url)
                if prev is None or score > prev.score:
                    found[url] = SocialCandidate(url=url, title=title, snippet=hit.snippet, score=score)
            # Early-stop to save SearXNG calls & latency once we have a strong candidate
            if found and max(c.score for c in found.values()) >= 88.0:
                break
        # Keep top 5 whenever cross-script queries may be returned (Arabic name or EN->AR alias)
        limit_n = 5 if (re.search(r"[\u0600-\u06FF]", query_name) or ar_alias) else 3
        top = sorted(found.values(), key=lambda c: c.score, reverse=True)[:limit_n]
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
        known: dict | None = None,
        max_queries: int | None = None,
        url_override: str | None = None,
        extra_candidates: list[SocialCandidate] | None = None,
        search_hits: list[SearchHit] | None = None,
    ) -> tuple[SocialLookupResult, list[str]]:
        if not self.enabled:
            return SocialLookupResult(skipped_reason="social_disabled"), []
        with self._page_lock:
            if self.breaker.is_open():
                return SocialLookupResult(skipped_reason="circuit_open"), []

        queries_used: list[str] = []
        chosen_snippet = ""
        match_conf = ""
        if url_override:
            target = url_override
            cands: list[SocialCandidate] = []
        else:
            seeded = list(extra_candidates or [])
            if seeded and max(c.score for c in seeded) >= 88.0:
                # Reuse strong Facebook page already discovered in general search (0 extra queries!)
                cands = sorted(seeded, key=lambda c: c.score, reverse=True)[:3]
            else:
                found_cands, queries_used = self.find_candidates(
                    company_name, city=city, known=known, max_queries=max_queries, search_hits=search_hits,
                )
                merged_map: dict[str, SocialCandidate] = {c.url: c for c in found_cands}
                for sc in seeded:
                    prev = merged_map.get(sc.url)
                    if prev is None or sc.score > prev.score:
                        merged_map[sc.url] = sc
                limit_n = 5 if re.search(r"[\u0600-\u06FF]", company_name or "") else 3
                cands = sorted(merged_map.values(), key=lambda c: c.score, reverse=True)[:limit_n]
            if not cands:
                return SocialLookupResult(candidates=[], skipped_reason="no_candidates"), queries_used
            if (
                len(cands) == 1 and cands[0].score >= 85.0
            ) or (
                len(cands) >= 2 and cands[0].score >= 88.0 and (cands[0].score - cands[1].score) >= 20.0
            ):
                # Deterministic fast-path: skip LLM judge on clear winners (0 tokens)
                target = cands[0].url
                chosen_snippet = cands[0].snippet
                match_conf = "high"
            elif self.judge_fn is not None:
                cand_dicts = [
                    {"url": c.url, "title": c.title, "snippet": c.snippet, "score": round(c.score)}
                    for c in cands
                ]
                try:
                    pick = self.judge_fn(company_name, country, city, cand_dicts, known)
                except TypeError:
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

        with self._page_lock:
            if self.breaker.is_open():
                return SocialLookupResult(skipped_reason="circuit_open"), queries_used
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
