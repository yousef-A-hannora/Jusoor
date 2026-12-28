"""Evidence registry, URL verification, recency decay, Arabic/English folding, and PII sanitizer."""

from __future__ import annotations

import asyncio
import ipaddress
import math
import re
import socket
import ssl
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import lru_cache
from datetime import date, datetime, timezone
from typing import Literal
from urllib.parse import urljoin, urlparse, urlunparse

from agents.scorer.schemas import ContactInfo, EvidenceRecord, SignalType

# Arabic diacritics & letter normalization (consistent with collector discovery.py & profiler offline.py)
_ARABIC_FOLD = str.maketrans({
    "أ": "ا",
    "إ": "ا",
    "آ": "ا",
    "ٱ": "ا",
    "ة": "ه",
    "ى": "ي",
    "ؤ": "و",
    "ئ": "ي",
})
_ARABIC_DIACRITICS = re.compile(r"[\u0610-\u061A\u064B-\u065F\u0670\u0640]")
_NON_WORD = re.compile(r"[^\w\u0600-\u06FF]+")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_PHONE_RE = re.compile(r"(?:\+|00)?\d[\d\s().\-]{6,}\d")
_ISO_DATE_LIKE_RE = re.compile(r"^\d{4}[-/]\d{1,2}[-/]\d{1,2}$")
_YEAR_MONTH_DAY_RE = re.compile(r"\b(20\d{2}|19\d{2})[-/](\d{1,2})[-/](\d{1,2})\b")
_YEAR_MONTH_RE = re.compile(r"\b(20\d{2}|19\d{2})[-/](\d{1,2})\b")
_YEAR_ONLY_RE = re.compile(r"\b(20\d{2}|19\d{2})\b")
_MONTH_NAMES = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6,
    "jul": 7, "july": 7, "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}
_MONTH_YEAR_RE = re.compile(
    r"\b(" + "|".join(_MONTH_NAMES.keys()) + r")[a-z]*\.?\s+(20\d{2}|19\d{2})\b",
    re.IGNORECASE,
)

# Shared country normalization across English/Arabic names and ISO-2 codes.
_COUNTRY_CODE_MAP: dict[str, str] = {
    "egypt": "EG", "eg": "EG", "مصر": "EG", "جمهورية مصر العربية": "EG", "جمهوريه مصر العربيه": "EG",
    "saudi arabia": "SA", "saudi": "SA", "ksa": "SA", "sa": "SA", "السعوديه": "SA", "المملكه العربيه السعوديه": "SA",
    "uae": "AE", "united arab emirates": "AE", "emirates": "AE", "ae": "AE", "الامارات": "AE",
    "kuwait": "KW", "kw": "KW", "الكويت": "KW",
    "bahrain": "BH", "bh": "BH", "البحرين": "BH",
    "qatar": "QA", "qa": "QA", "قطر": "QA",
    "oman": "OM", "om": "OM", "عمان": "OM", "سلطنه عمان": "OM",
    "jordan": "JO", "jo": "JO", "الاردن": "JO",
    "mena": "MENA", "middle east": "MENA", "الشرق الاوسط": "MENA",
}

# E.164 rules matching `agents/collector/warehouse/build.py` (country_code, allowed_national_lengths)
_PHONE_RULES: dict[str, tuple[str, tuple[int, ...]]] = {
    "EG": ("20", (8, 9, 10)),
    "SA": ("966", (8, 9)),
    "AE": ("971", (8, 9)),
    "KW": ("965", (8,)),
    "BH": ("973", (8,)),
    "QA": ("974", (8,)),
    "OM": ("968", (8,)),
    "JO": ("962", (8, 9)),
}

# Matches freemail / consumer mailbox list in `agents/collector/warehouse/build.py`.
FREEMAIL_DOMAINS: frozenset[str] = frozenset({
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.uk", "yahoo.fr", "ymail.com",
    "rocketmail.com", "hotmail.com", "hotmail.co.uk", "hotmail.fr", "outlook.com",
    "outlook.sa", "live.com", "msn.com", "icloud.com", "me.com", "mac.com", "aol.com",
    "mail.com", "gmx.com", "yandex.com", "yandex.ru", "protonmail.com", "proton.me",
    "zoho.com", "mail.ru", "qq.com", "163.com", "inbox.com",
    "emirates.net.ae", "eim.ae", "link.net", "tedata.net.eg", "windowslive.com",
    "facebook.com", "gmai.com", "gmail.con", "gmail.co", "hotmail.con", "yahoo.con",
    "live.co.uk",
})

# Generic company-role email tokens accepted unconditionally on non-freemail domains
# (including dotted/hyphenated combinations such as `customer.service@`, `export.sales@`).
_ROLE_TOKENS: frozenset[str] = frozenset({
    "info", "information", "sales", "contact", "contactus", "hello", "support",
    "tech", "technical", "customer", "customerservice", "cs", "care",
    "export", "exports", "import", "imports", "logistics", "shipping",
    "procurement", "purchasing", "purchase", "supply", "supplier", "suppliers", "vendor", "vendors",
    "business", "b2b", "bd", "commercial", "trade", "trading", "wholesale",
    "orders", "order", "inquiry", "inquiries", "enquiries", "enquiry", "quote", "quotes",
    "office", "headquarters", "hq", "admin", "administration", "general", "operations", "ops",
    "marketing", "pr", "public", "relations", "media", "press", "communications",
    "hr", "humanresources", "jobs", "careers", "career", "recruitment", "talent",
    "tender", "tenders", "rfq", "bids", "bidding", "contracts",
    "team", "corp", "corporate", "group", "company", "factory", "plant",
    "help", "helpdesk", "service", "services", "billing", "accounts", "accounting",
    "finance", "legal", "compliance", "quality", "qa", "qc",
    "reception", "frontdesk", "mail", "mailbox", "webmaster", "noreply",
})

# Personal mailbox patterns such as `john.smith`, `ahmed_hassan`, `sara.ali92`.
_PERSONAL_SPLIT_RE = re.compile(r"^[a-z]{2,}[._\-][a-z]{2,}\d{0,4}$")
_LOCAL_PART_SPLIT_RE = re.compile(r"[._\-+]+")
_PHONE_SPLIT_RE = re.compile(r"\s*(?:/|,|;|\bor\b|\bext\.?\b|\bx\d+\b)", re.IGNORECASE)


def fold_text(text: str | None) -> str:
    """Normalize Arabic and English text for deterministic matching."""
    if not text:
        return ""
    cleaned = _ARABIC_DIACRITICS.sub("", str(text)).lower().translate(_ARABIC_FOLD)
    return _NON_WORD.sub(" ", cleaned).strip()


def normalize_country_code(value: str | None) -> str:
    """Normalize country name (English/Arabic) or ISO code to uppercase code (e.g. 'Egypt' -> 'EG')."""
    if not value:
        return ""
    folded = fold_text(value)
    if not folded:
        return ""
    return _COUNTRY_CODE_MAP.get(folded, folded.upper())


def tokenize(text: str | None, min_len: int = 2) -> set[str]:
    folded = fold_text(text)
    if not folded:
        return set()
    return {tok for tok in folded.split() if len(tok) >= min_len}


def has_arabic(text: str | None) -> bool:
    if not text:
        return False
    return bool(re.search(r"[\u0600-\u06FF]", str(text)))


# RFC 2606 / local placeholder domains that must not appear as live citations
_PLACEHOLDER_HOSTS: frozenset[str] = frozenset({
    "example.com",
    "example.org",
    "example.net",
    "localhost",
    "127.0.0.1",
    "0.0.0.0",
    "::1",
})
_PLACEHOLDER_TLDS: tuple[str, ...] = (
    ".example",
    ".test",
    ".invalid",
    ".localhost",
)
_VALIDATOR_USER_AGENT = "JusoorSourceValidator/1.0 (+https://github.com/yousef-A-hannora/Jusoor)"


@dataclass
class UrlCheckResult:
    """Outcome of validating a single source URL."""

    original_url: str
    status: Literal["ok", "repaired", "bot_blocked", "placeholder", "dead"]
    http_status: int | None = None
    final_url: str | None = None
    reason: str = ""


def is_placeholder_url(url: str | None) -> bool:
    """Return True for RFC 2606 placeholder or loopback/local URLs."""
    if not url or not isinstance(url, str):
        return False
    candidate = url.strip()
    if not candidate:
        return False
    if "://" not in candidate:
        candidate = "https://" + candidate
    try:
        parsed = urlparse(candidate)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        return False
    if host in _PLACEHOLDER_HOSTS:
        return True
    if any(host.endswith("." + ph) for ph in ("example.com", "example.org", "example.net")):
        return True
    if any(host.endswith(tld) for tld in _PLACEHOLDER_TLDS):
        return True
    return False


def is_valid_http_url(url: str | None, *, allow_placeholder: bool = True) -> bool:
    """Strict verification that a citation is a real http/https URL with a host."""
    if not url or not isinstance(url, str):
        return False
    candidate = url.strip()
    if not candidate:
        return False
    try:
        parsed = urlparse(candidate)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    if not (host and "." in host and " " not in host and not host.endswith(".invalid")):
        return False
    if not allow_placeholder and is_placeholder_url(candidate):
        return False
    return True


@lru_cache(maxsize=1)
def _build_ssl_context() -> ssl.SSLContext:
    """Use certifi's CA bundle when installed so valid HTTPS chains succeed on Windows."""
    try:
        import certifi  # type: ignore[import-not-found]
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def _classify_network_error(exc: Exception) -> str:
    """Tag TLS-chain and timeout failures distinctly from dead 404/410 links."""
    msg = str(exc or "")
    low = msg.lower()
    exc_name = type(exc).__name__
    if (
        isinstance(exc, ssl.SSLError)
        or "ssl" in exc_name.lower()
        or "certificate" in low
        or "tls" in low
    ):
        return f"tls_error: {exc_name}: {msg[:110]}"
    if isinstance(exc, TimeoutError) or "timeout" in exc_name.lower() or "timed out" in low:
        return f"timeout: {exc_name}: {msg[:110]}"
    return f"{exc_name}: {msg[:120]}"


_MAX_REDIRECTS = 5
_WAF_MARKERS = ("cloudflare", "cf-chl", "just a moment", "attention required", "captcha", "challenge", "ddos protection", "access denied")


class _UnsafeUrl(Exception):
    """Raised when a URL (or redirect hop) is not a public http(s) target."""


def _is_public_ip(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(addr.split("%", 1)[0])
    except ValueError:
        return False
    if getattr(ip, "ipv4_mapped", None) is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not (
        ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
        or ip.is_reserved or ip.is_unspecified
    )


def _assert_public_url(url: str) -> None:
    """SSRF guard: http(s) only and every resolved address must be public."""
    try:
        parsed = urlparse(url)
        host = parsed.hostname
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as exc:
        raise _UnsafeUrl("bad_url") from exc
    if parsed.scheme not in ("http", "https") or not host:
        raise _UnsafeUrl("bad_scheme_or_host")
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise _UnsafeUrl(f"dns_error: {exc}"[:120]) from exc
    addrs = {info[4][0] for info in infos}
    if not addrs or not all(_is_public_ip(a) for a in addrs):
        raise _UnsafeUrl("non_public_address")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # noqa: D401
        return None


def _send_once(method: str, url: str, timeout: float, ssl_ctx, headers: dict) -> tuple[int, str, str]:
    """One request, no redirect following: (status, location, body_snippet)."""
    try:
        import httpx2  # type: ignore[import-not-found]
    except ImportError:
        httpx2 = None
    if httpx2 is not None:
        with httpx2.Client(follow_redirects=False, timeout=timeout, verify=ssl_ctx, headers=headers) as client:
            with client.stream(method, url) as resp:
                code = int(resp.status_code or 0)
                snippet = ""
                if code == 503 and method != "HEAD":
                    buf = bytearray()
                    for chunk in resp.iter_bytes():
                        if not chunk:
                            continue
                        buf.extend(chunk[: 4096 - len(buf)])
                        if len(buf) >= 4096:
                            break
                    snippet = bytes(buf).decode("utf-8", "ignore")
                return code, str(resp.headers.get("location") or ""), snippet
    opener = urllib.request.build_opener(_NoRedirect(), urllib.request.HTTPSHandler(context=ssl_ctx))
    req = urllib.request.Request(url, headers=headers, method=method)
    try:
        with opener.open(req, timeout=timeout) as resp:
            return int(getattr(resp, "status", 200) or 200), "", ""
    except urllib.error.HTTPError as exc:
        snippet = ""
        if int(exc.code or 0) == 503 and method != "HEAD":
            try:
                snippet = exc.read(4096).decode("utf-8", "ignore")
            except Exception:
                snippet = ""
        return int(exc.code or 0), str(exc.headers.get("Location") or "") if exc.headers else "", snippet


def _fetch_following(method: str, url: str, timeout: float, ssl_ctx, headers: dict) -> tuple[int, str, str]:
    """Follow up to 5 redirects manually, validating scheme + resolved IP on every hop."""
    current = url
    for _ in range(_MAX_REDIRECTS + 1):
        _assert_public_url(current)
        code, location, snippet = _send_once(method, current, timeout, ssl_ctx, headers)
        if code in (301, 302, 303, 307, 308) and location:
            current = urljoin(current, location)
            continue
        return code, current, snippet
    return 0, current, "too_many_redirects"


def _is_waf_challenge(code: int, snippet: str) -> bool:
    low = (snippet or "").lower()
    return code == 503 and any(m in low for m in _WAF_MARKERS)


def _default_http_check(url: str, timeout: float = 8.0) -> tuple[int, str, str]:
    """Polite HEAD with one GET fallback (405/501/403 or non-transport failure).

    SSRF-guarded (public IPs only, manual redirects), never bypasses bot/CAPTCHA gates, and does not
    retry GET after a DNS/TLS/connect-timeout failure (would only double the wait).
    """
    headers = {"User-Agent": _VALIDATOR_USER_AGENT}
    ssl_ctx = _build_ssl_context()
    head_result: tuple[int, str, str] | None = None
    for method in ("HEAD", "GET"):
        try:
            code, final, snippet = _fetch_following(method, url, timeout, ssl_ctx, headers)
        except _UnsafeUrl as exc:
            return 0, "", f"ssrf_blocked: {exc}"
        except Exception as exc:
            err = _classify_network_error(exc)
            low = (type(exc).__name__ + " " + err).lower()
            hard = err.startswith(("tls_error", "timeout")) or any(k in low for k in ("connect", "gaierror", "name or service", "getaddrinfo"))
            if method == "HEAD" and not hard:
                continue
            if method == "GET" and head_result is not None and head_result[0] == 403:
                return head_result
            return 0, "", err
        if snippet == "too_many_redirects":
            return 0, "", "too_many_redirects"
        if _is_waf_challenge(code, snippet):
            return 503, final, "http_503_bot_challenge"
        if method == "HEAD" and code in (405, 501, 403, 503):
            head_result = (code, final, f"http_{code}")
            continue
        if 200 <= code < 400:
            return code, final, ""
        if method == "GET" and head_result is not None and head_result[0] == 403:
            return head_result
        return code, final, f"http_{code}"
    if head_result is not None:
        return head_result
    return 0, "", "unreachable"


def _normalize_url_for_compare(url: str) -> str:
    """Normalize trivial differences (trailing slash on bare host, fragment) when comparing redirects."""
    parsed = urlparse(url.strip())
    path = parsed.path or "/"
    return urlunparse((parsed.scheme.lower(), parsed.netloc.lower(), path, parsed.params, parsed.query, ""))


async def validate_urls_async(
    urls: Iterable[str],
    *,
    timeout: float = 8.0,
    max_concurrency: int = 8,
    allow_homepage_fallback: bool = True,
    fetcher: Callable[[str], tuple[int, str, str]] | None = None,
) -> dict[str, UrlCheckResult]:
    """Validate and safely repair a batch of source URLs concurrently.

    - Placeholder/RFC 2606/loopback URLs are rejected immediately without network I/O.
    - Redirects (including http -> https and moved subpages) are repaired to `final_url`.
    - 401/403/429 responses are preserved as `bot_blocked` (never bypassed).
    - 404/410 subpages optionally fall back to the verified homepage URL.
    """
    unique_urls: list[str] = []
    seen: set[str] = set()
    for raw in urls:
        if not raw or not isinstance(raw, str):
            continue
        cleaned = raw.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            unique_urls.append(cleaned)

    if not unique_urls:
        return {}

    sem = asyncio.Semaphore(max(1, int(max_concurrency)))

    async def _probe(target: str) -> tuple[int, str, str]:
        if fetcher is not None:
            return await asyncio.to_thread(fetcher, target)
        return await asyncio.to_thread(_default_http_check, target, timeout)

    async def _check_one(url: str) -> tuple[str, UrlCheckResult]:
        if not is_valid_http_url(url, allow_placeholder=True):
            return url, UrlCheckResult(original_url=url, status="dead", final_url=None, reason="invalid_url_syntax")
        if is_placeholder_url(url):
            return url, UrlCheckResult(original_url=url, status="placeholder", final_url=None, reason="placeholder_domain")

        async with sem:
            code, final_url, err = await _probe(url)
            if 200 <= code < 400:
                resolved = (final_url or url).strip()
                if is_placeholder_url(resolved) or not is_valid_http_url(resolved):
                    return url, UrlCheckResult(original_url=url, status="dead", http_status=code, final_url=None, reason="redirect_to_placeholder")
                if _normalize_url_for_compare(resolved) != _normalize_url_for_compare(url):
                    return url, UrlCheckResult(
                        original_url=url,
                        status="repaired",
                        http_status=code,
                        final_url=resolved,
                        reason="redirect_repaired",
                    )
                return url, UrlCheckResult(
                    original_url=url,
                    status="ok",
                    http_status=code,
                    final_url=resolved,
                    reason="ok",
                )

            if code in (401, 403, 429) or "bot_challenge" in (err or ""):
                return url, UrlCheckResult(
                    original_url=url,
                    status="bot_blocked",
                    http_status=code,
                    final_url=url,
                    reason=f"http_{code}_bot_or_rate_limited",
                )

            parsed = urlparse(url)
            if parsed.scheme.lower() == "http" and (code == 0 or code >= 400):
                https_url = urlunparse(("https", parsed.netloc, parsed.path, parsed.params, parsed.query, parsed.fragment))
                c2, f2, _ = await _probe(https_url)
                if 200 <= c2 < 400:
                    resolved = (f2 or https_url).strip()
                    if not is_placeholder_url(resolved) and is_valid_http_url(resolved):
                        return url, UrlCheckResult(
                            original_url=url,
                            status="repaired",
                            http_status=c2,
                            final_url=resolved,
                            reason="upgraded_to_https",
                        )

            if code in (404, 410) and allow_homepage_fallback and parsed.path not in ("", "/"):
                home_url = f"{parsed.scheme}://{parsed.netloc}/"
                c_home, f_home, _ = await _probe(home_url)
                if 200 <= c_home < 400:
                    resolved = (f_home or home_url).strip()
                    if not is_placeholder_url(resolved) and is_valid_http_url(resolved):
                        return url, UrlCheckResult(
                            original_url=url,
                            status="repaired",
                            http_status=c_home,
                            final_url=resolved,
                            reason="subpage_404_repaired_to_homepage",
                        )

            return url, UrlCheckResult(
                original_url=url,
                status="dead",
                http_status=code or None,
                final_url=None,
                reason=err or f"http_{code}",
            )

    pairs = await asyncio.gather(*(_check_one(u) for u in unique_urls))
    return dict(pairs)


def extract_domain(url: str | None) -> str | None:
    if not url:
        return None
    candidate = url.strip()
    if "://" not in candidate:
        candidate = "https://" + candidate
    try:
        parsed = urlparse(candidate)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if host.startswith("m."):
        host = host[2:]
    return host if "." in host else None


def normalize_website(url: str | None) -> str | None:
    if not url:
        return None
    candidate = str(url).strip()
    if not candidate:
        return None
    if "://" not in candidate:
        candidate = "https://" + candidate
    return candidate if is_valid_http_url(candidate) else None


def normalize_phone(phone: str | None, country: str | None = None) -> str | None:
    """Validate and normalize a company phone number (8-15 digits; E.164 when country is known)."""
    if not phone or not isinstance(phone, str):
        return None
    primary = _PHONE_SPLIT_RE.split(phone.strip())[0].strip()
    if not primary:
        return None
    has_intl_prefix = primary.startswith("+") or re.sub(r"\D", "", primary).startswith("00")
    digits = re.sub(r"\D", "", primary)
    if digits.startswith("00"):
        digits = digits[2:]
    if not digits or len(set(digits)) == 1:
        # Reject placeholders like '00000000' or 'N/A'
        return None

    if has_intl_prefix:
        return f"+{digits}" if 8 <= len(digits) <= 15 else None

    cc = normalize_country_code(country)
    rule = _PHONE_RULES.get(cc)
    if rule is not None:
        code, allowed_lens = rule
        if digits.startswith(code) and (len(digits) - len(code)) in allowed_lens:
            return f"+{digits}"
        if digits.startswith("0") and (len(digits) - 1) in allowed_lens:
            return f"+{code}{digits[1:]}"
        if len(digits) in allowed_lens:
            return f"+{code}{digits}"

    # Fallback when country is unknown: keep only plausible 8-15 digit numbers
    if 8 <= len(digits) <= 15:
        return primary
    return None


def is_company_email(email: str | None) -> bool:
    """Return True only for plausible company-channel emails (never freemail or `first.last@`)."""
    if not email or not isinstance(email, str):
        return False
    cleaned = email.strip().lower()
    if "@" not in cleaned or " " in cleaned:
        return False
    local, _, domain = cleaned.partition("@")
    if not local or not domain or "." not in domain:
        return False
    if domain in FREEMAIL_DOMAINS or any(domain.endswith("." + fm) for fm in FREEMAIL_DOMAINS):
        return False

    parts = [re.sub(r"\d+$", "", p) for p in _LOCAL_PART_SPLIT_RE.split(local) if p]
    joined = "".join(parts)
    if local in _ROLE_TOKENS or joined in _ROLE_TOKENS or any(p in _ROLE_TOKENS for p in parts):
        return True

    # Filter personal `first.last@`, `first_last@`, `first-last99@` mailboxes when no role token is present.
    if _PERSONAL_SPLIT_RE.match(local):
        return False
    return True


def sanitize_contact(
    phone: str | None = None,
    email: str | None = None,
    website: str | None = None,
    country: str | None = None,
) -> ContactInfo:
    """Return company-only contact details; strips freemail/personal emails, bad phones, and invalid URLs."""
    clean_phone = normalize_phone(phone, country=country)
    clean_email = str(email).strip().lower() if is_company_email(email) else None
    clean_website = normalize_website(website)
    return ContactInfo(phone=clean_phone, email=clean_email, website=clean_website)


def scrub_pii_text(text: str | None) -> str:
    """Remove raw email addresses and phone numbers from displayed explanation text without mangling dates or Wikidata Q-IDs."""
    if not text:
        return ""
    src = str(text)
    scrubbed = _EMAIL_RE.sub("[redacted-email]", src)

    def _replace_phone(match: re.Match[str]) -> str:
        raw = match.group(0)
        # Preserve Wikidata entity IDs like 'Q135478610'
        start = match.start()
        if start > 0 and scrubbed[start - 1] in ("Q", "q") and raw.isdigit():
            return raw
        # Preserve standalone ISO dates (e.g. '2026-10-15') or '2026 (2026-10-15'
        if _ISO_DATE_LIKE_RE.match(raw.strip()):
            return raw
        if "(" in raw or ")" in raw:
            # Never swallow a year before an opening parenthesis holding a date: e.g. '2026 (2026-10-15'
            if re.search(r"(?:19|20)\d{2}\s*\(\s*(?:19|20)\d{2}", raw):
                return raw
        digits = re.sub(r"\D", "", raw)
        if len(digits) < 8:
            return raw
        return "[redacted-phone]"

    scrubbed = _PHONE_RE.sub(_replace_phone, scrubbed)
    return re.sub(r"\s+", " ", scrubbed).strip()


def parse_date(value: str | date | datetime | None) -> date | None:
    """Parse common ISO, slash, or 'October 2026' date strings into a `date`."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    # Fast ISO prefix check
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        pass
    m = _YEAR_MONTH_DAY_RE.search(text)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            return date(y, mo, d)
        except ValueError:
            pass
    m = _MONTH_YEAR_RE.search(text)
    if m:
        mo = _MONTH_NAMES.get(m.group(1).lower()[:3], 1)
        y = int(m.group(2))
        try:
            return date(y, mo, 1)
        except ValueError:
            pass
    m = _YEAR_MONTH_RE.search(text)
    if m:
        y, mo = int(m.group(1)), int(m.group(2))
        try:
            return date(y, mo, 1)
        except ValueError:
            pass
    m = _YEAR_ONLY_RE.search(text)
    if m:
        try:
            return date(int(m.group(1)), 6, 1)
        except ValueError:
            pass
    return None


def recency_decay(
    observed_date: str | date | datetime | None,
    reference_date: date | None = None,
    half_life_months: float = 12.0,
    unknown_factor: float = 0.3,
    min_factor: float = 0.15,
    max_age_months: float | None = 24.0,
) -> float:
    """Exponential recency decay: 1.0 today, 0.5 at `half_life_months`, 0.0 past `max_age_months`."""
    parsed = parse_date(observed_date)
    if parsed is None:
        return round(max(min_factor, min(1.0, unknown_factor)), 4)
    ref = reference_date or datetime.now(timezone.utc).date()
    age_days = max(0, (ref - parsed).days)
    age_months = age_days / 30.4375
    if max_age_months is not None and age_months > max_age_months:
        return 0.0
    if half_life_months <= 0:
        return 1.0
    factor = math.exp(-math.log(2.0) * age_months / half_life_months)
    return round(max(min_factor, min(1.0, factor)), 4)


class EvidenceRegistry:
    """Immutable per-lead pool of verified, URL-backed `EvidenceRecord` entries."""

    def __init__(
        self,
        reference_date: date | None = None,
        half_life_months: float = 12.0,
        unknown_factor: float = 0.3,
        min_factor: float = 0.15,
        max_age_months: float | None = 24.0,
    ):
        self.reference_date = reference_date or datetime.now(timezone.utc).date()
        self.half_life_months = half_life_months
        self.unknown_factor = unknown_factor
        self.min_factor = min_factor
        self.max_age_months = max_age_months
        self._records: dict[str, EvidenceRecord] = {}
        self._dedup_keys: set[tuple[str, str, str]] = set()
        self._verified_urls: set[str] = set()
        self._counter = 0

    def register(
        self,
        *,
        signal_type: SignalType,
        claim: str,
        source_url: str | None,
        snippet: str = "",
        observed_date: str | None = None,
        source_name: str = "lead",
        trust_weight: float = 0.9,
        evidence_id: str | None = None,
    ) -> EvidenceRecord | None:
        """Validate URL, compute recency decay, deduplicate, and store an `EvidenceRecord`."""
        if not is_valid_http_url(source_url):
            return None
        clean_url = str(source_url).strip()
        clean_claim = scrub_pii_text(claim)
        if not clean_claim:
            return None
        clean_snippet = scrub_pii_text(snippet)[:400]
        dedup_key = (signal_type, clean_url.lower(), fold_text(clean_claim)[:120])
        if dedup_key in self._dedup_keys:
            return None
        self._dedup_keys.add(dedup_key)

        parsed = parse_date(observed_date)
        iso_date = parsed.isoformat() if parsed else None
        decay = recency_decay(
            parsed,
            reference_date=self.reference_date,
            half_life_months=self.half_life_months,
            unknown_factor=self.unknown_factor,
            min_factor=self.min_factor,
            max_age_months=self.max_age_months,
        )

        self._counter += 1
        ev_id = evidence_id or f"ev_{self._counter:02d}"
        while ev_id in self._records:
            self._counter += 1
            ev_id = f"ev_{self._counter:02d}"

        record = EvidenceRecord(
            evidence_id=ev_id,
            signal_type=signal_type,
            claim=clean_claim[:300],
            source_url=clean_url,
            snippet=clean_snippet,
            observed_date=iso_date,
            source_name=source_name,
            recency_weight=decay,
            trust_weight=max(0.0, min(1.0, float(trust_weight))),
        )
        self._records[ev_id] = record
        self._verified_urls.add(clean_url)
        return record

    def register_record(self, record: EvidenceRecord) -> EvidenceRecord | None:
        return self.register(
            signal_type=record.signal_type,
            claim=record.claim,
            source_url=record.source_url,
            snippet=record.snippet,
            observed_date=record.observed_date,
            source_name=record.source_name,
            trust_weight=record.trust_weight,
            evidence_id=record.evidence_id,
        )

    def add_verified_url(self, url: str | None) -> bool:
        if not is_valid_http_url(url):
            return False
        self._verified_urls.add(str(url).strip())
        return True

    def get(self, evidence_id: str) -> EvidenceRecord | None:
        return self._records.get(evidence_id)

    def verify_url(self, url: str | None) -> bool:
        if not is_valid_http_url(url):
            return False
        return str(url).strip() in self._verified_urls

    def records(self) -> list[EvidenceRecord]:
        return list(self._records.values())

    def by_signal_type(self, signal_type: SignalType) -> list[EvidenceRecord]:
        return [r for r in self._records.values() if r.signal_type == signal_type]

    def all_verified_urls(self) -> list[str]:
        return sorted(self._verified_urls)

    def distinct_domains(self) -> set[str]:
        domains: set[str] = set()
        for url in self._verified_urls:
            dom = extract_domain(url)
            if dom:
                domains.add(dom)
        return domains
