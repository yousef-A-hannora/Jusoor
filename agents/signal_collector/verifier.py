"""3-stage verification pipeline for Jusoor's 24/7 buying-signal collector (uses pinned SIGNAL_CHECK)."""

from __future__ import annotations

import logging
import math
import os
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Iterable
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from agents.scorer.evidence import (
    extract_domain,
    is_placeholder_url,
    is_valid_http_url,
    normalize_country_code,
    parse_date,
    scrub_pii_text,
)
from agents.scorer.live_search import (
    ALLOWED_LIVE_SIGNAL_TYPES,
    MAX_SIGNAL_AGE_MONTHS,
    QUOTE_MIN_CHARS,
    _SOCIAL_SKIP_HOSTS,
    resolve_signal_check_models,
    signal_check_min_confidence,
)
from agents.scorer.prompts import SIGNAL_VERIFY_PROMPT
from agents.signal_collector.matcher import CompanyTarget
from shared import llm
from shared.service import Later

logger = logging.getLogger("jusoor.signal_collector.verifier")

_TRACKING_PARAMS = frozenset({
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "utm_id", "fbclid", "gclid", "mc_cid", "mc_eid", "ref", "source",
})
_SIGNAL_COUNTRIES = frozenset({"EG", "SA", "AE", "KW", "BH", "QA", "OM", "JO", "MENA"})
_HIGH_INTENT_TYPES = frozenset({
    "expansion", "new_product", "hiring", "tender", "trade_show", "regulation", "funding",
})
_SHORT_TTL_TYPES = frozenset({"hiring", "tender"})
_SHORT_TTL_DAYS = 90
_META_DATE_RE = re.compile(
    r'(?:article:published_time|datePublished|pubdate)["\']?\s*(?:content=|:)\s*["\']([^"\']+)',
    re.IGNORECASE,
)


@dataclass(frozen=True)
class RawCandidate:
    company: CompanyTarget
    url: str
    title: str
    text: str
    source: str
    source_kind: str
    published_text: str | None = None
    published_date: str | None = None
    expires_at: str | None = None
    default_signal_type: str | None = None
    role_hint: str | None = None


@dataclass(frozen=True)
class VerifiedSignal:
    company_key: str
    country: str | None
    signal_type: str
    evidence: str
    quote: str
    evidence_url: str
    source: str
    source_kind: str
    published_text: str | None
    published_date: date | None
    expires_at: date | None
    confidence: float | None
    verifier_model: str
    role: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


def canonicalize_url(url: str) -> str:
    """Normalize scheme/host (stripping default :80/:443), sort non-tracking query params, and drop fragments."""
    cleaned = str(url or "").strip()
    if not cleaned:
        return ""
    try:
        parsed = urlparse(cleaned)
        port = parsed.port
    except ValueError:
        return ""
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if scheme not in ("http", "https") or not host:
        return ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    is_default_port = (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    netloc = host if (port is None or is_default_port) else f"{host}:{port}"
    kept_q = sorted(
        (k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in _TRACKING_PARAMS
    )
    return urlunparse((
        scheme,
        netloc,
        parsed.path or "/",
        "",
        urlencode(kept_q),
        "",
    ))


def extract_meta_date(html_or_text: str | None) -> date | None:
    if not html_or_text:
        return None
    match = _META_DATE_RE.search(html_or_text[:40_000])
    if match:
        return parse_date(match.group(1))
    return None


def _batch_size() -> int:
    raw = os.environ.get("SIGNAL_CHECK_BATCH_SIZE", "8")
    try:
        return max(1, min(15, int(raw)))
    except ValueError:
        return 8


def _is_too_old(sig_date: date, sig_type: str | None, ref_date: date) -> bool:
    # Allow +1 day timezone tolerance for MENA feeds, and up to +180 days for upcoming trade_show events.
    max_future_days = 180 if sig_type == "trade_show" else 1
    if sig_date > ref_date + timedelta(days=max_future_days):
        return True
    age_days = max(0, (ref_date - sig_date).days)
    if sig_type in _SHORT_TTL_TYPES:
        return age_days > _SHORT_TTL_DAYS
    return (age_days / 30.4375) > MAX_SIGNAL_AGE_MONTHS


def _normalize_existing_pairs(existing_keys: Iterable[tuple[str, ...]] | None) -> set[tuple[str, str]]:
    if not existing_keys:
        return set()
    pairs: set[tuple[str, str]] = set()
    for entry in existing_keys:
        if len(entry) >= 2:
            raw_url = entry[-1]
            canon = canonicalize_url(raw_url) or str(raw_url or "").strip()
            if entry[0] and canon:
                pairs.add((entry[0], canon))
    return pairs


class SignalVerifier:
    """Stage 1 Python pre-filter -> Stage 2 batched pinned SIGNAL_CHECK -> Stage 3 Python post-gate."""

    def __init__(
        self,
        *,
        model: str | None = None,
        fallback_model: str | None = None,
        min_confidence: float | None = None,
        batch_size: int | None = None,
        reference_date: date | None = None,
    ):
        self.primary_model, self.fallback_model = resolve_signal_check_models(
            model=model, fallback_model=fallback_model
        )
        self.min_confidence = (
            signal_check_min_confidence()
            if min_confidence is None
            else max(0.0, min(1.0, float(min_confidence)))
        )
        self.batch_size = _batch_size() if batch_size is None else max(1, int(batch_size))
        self.reference_date = reference_date

    def prefilter(
        self,
        candidates: Iterable[RawCandidate],
        *,
        existing_keys: set[tuple[str, str]] | None = None,
    ) -> list[dict[str, Any]]:
        """Stage 1: deterministic canonicalization, PII scrub, date bounds, and (company_key, canonical_url) dedup."""
        ref = self.reference_date or datetime.now(timezone.utc).date()
        seen_urls: set[tuple[str, str]] = set()
        accepted: list[dict[str, Any]] = []
        existing = _normalize_existing_pairs(existing_keys)

        for cand in candidates:
            canon = canonicalize_url(cand.url)
            if not canon or not is_valid_http_url(canon, allow_placeholder=False) or is_placeholder_url(canon):
                continue
            host = extract_domain(canon) or ""
            if host in _SOCIAL_SKIP_HOSTS or any(host.endswith("." + h) for h in _SOCIAL_SKIP_HOSTS):
                continue
            pair = (cand.company.company_key, canon)
            if pair in seen_urls or pair in existing:
                continue

            expires = parse_date(cand.expires_at) if cand.expires_at else None
            if expires is not None and expires < ref:
                continue

            pub_date = parse_date(cand.published_date) or parse_date(cand.published_text) or extract_meta_date(cand.text)
            if pub_date is not None and _is_too_old(pub_date, cand.default_signal_type, ref):
                continue

            clean_title = scrub_pii_text(cand.title)[:300]
            clean_text = scrub_pii_text(cand.text)[:800]
            combined = f"{clean_title} {clean_text}".strip()
            if len(combined) < 12:
                continue

            seen_urls.add(pair)
            accepted.append({
                "cand": cand,
                "url": canon,
                "title": clean_title,
                "text": clean_text,
                "combined": combined,
                "published_date": pub_date,
                "expires_at": expires,
            })
        return accepted

    async def verify_company_batch(
        self,
        company: CompanyTarget,
        candidates: list[RawCandidate],
        *,
        turn: Callable[[str], Any] | None = None,
        existing_keys: set[tuple[str, str]] | None = None,
    ) -> tuple[list[VerifiedSignal], bool]:
        """Run all 3 stages for one company's candidates; returns (verified_signals, all_calls_ok)."""
        staged = self.prefilter(candidates, existing_keys=existing_keys)
        if not staged:
            return [], True
        if not llm.available():
            logger.info("LLM unavailable; skipping SIGNAL_CHECK verification.")
            return [], False

        ref = self.reference_date or datetime.now(timezone.utc).date()
        verified: list[VerifiedSignal] = []
        all_ok = True

        company_info: dict[str, Any] = {
            "name": company.company_name,
            "country": company.country,
            "city": company.city or "",
            "domain": company.domain or extract_domain(company.website) or "",
        }
        if company.company_name_ar and company.company_name_ar != company.company_name:
            company_info["name_ar"] = company.company_name_ar

        for start in range(0, len(staged), self.batch_size):
            chunk = staged[start : start + self.batch_size]
            max_tokens = min(4096, max(1200, 260 * len(chunk)))
            payload = {
                "company": company_info,
                "results": [
                    {
                        "id": idx,
                        "title": item["title"],
                        "text": item["text"],
                        "url": item["url"],
                        "published_date": item["published_date"].isoformat() if item["published_date"] else None,
                    }
                    for idx, item in enumerate(chunk, start=1)
                ],
            }

            answer: Any = None
            used_model = self.primary_model
            for attempt, model_name in enumerate((self.primary_model, self.fallback_model)):
                if not model_name:
                    continue
                if turn is not None:
                    await turn("llm:signal_check")
                try:
                    resp = await llm.ask_json(
                        SIGNAL_VERIFY_PROMPT,
                        payload,
                        model=model_name,
                        max_tokens=max_tokens,
                        prompt_name="jusoor/scorer/verify-signals",
                    )
                except Later:
                    raise
                except Exception as exc:
                    if attempt == 0 and self.fallback_model:
                        logger.warning(
                            "SIGNAL_CHECK primary %s failed (%s); retrying fallback %s",
                            model_name, exc, self.fallback_model,
                        )
                        continue
                    logger.warning("SIGNAL_CHECK failed (%s): %s", model_name, exc)
                    all_ok = False
                    break
                if isinstance(resp, dict) and isinstance(resp.get("results"), list):
                    answer = resp
                    used_model = model_name
                    break
                if attempt == 0 and self.fallback_model:
                    logger.warning(
                        "SIGNAL_CHECK primary %s returned bad JSON shape; retrying fallback %s",
                        model_name, self.fallback_model,
                    )
                    continue
                all_ok = False

            if not isinstance(answer, dict) or not isinstance(answer.get("results"), list):
                continue

            seen_ids: set[int] = set()
            for row in answer["results"]:
                if not isinstance(row, dict):
                    continue
                raw_id = row.get("id")
                if isinstance(raw_id, bool) or not isinstance(raw_id, int):
                    continue
                if raw_id < 1 or raw_id > len(chunk) or raw_id in seen_ids:
                    continue
                seen_ids.add(raw_id)

                if row.get("same_company") is not True or row.get("is_event") is not True:
                    continue

                raw_conf = row.get("confidence")
                if raw_conf is None or isinstance(raw_conf, bool) or not isinstance(raw_conf, (int, float)):
                    continue
                conf_num = float(raw_conf)
                if not math.isfinite(conf_num) or conf_num < self.min_confidence or conf_num > 1.0:
                    continue
                conf_val = round(conf_num, 4)

                sig_type = str(row.get("type") or "").strip().lower()
                if sig_type not in ALLOWED_LIVE_SIGNAL_TYPES:
                    continue

                item = chunk[raw_id - 1]
                cand: RawCandidate = item["cand"]
                quote = str(row.get("quote") or "").strip()
                if not llm.quoted(quote, item["combined"], min_chars=QUOTE_MIN_CHARS):
                    continue

                if item["published_date"] is not None and _is_too_old(item["published_date"], sig_type, ref):
                    continue
                parsed_date = parse_date(row.get("date")) if row.get("date") else None
                if parsed_date is None:
                    parsed_date = item["published_date"]
                if parsed_date is not None and _is_too_old(parsed_date, sig_type, ref):
                    continue

                expires_at = item["expires_at"]
                if expires_at is not None and expires_at < ref:
                    continue

                evidence = scrub_pii_text(str(row.get("evidence") or quote))[:300].strip()
                if not evidence:
                    evidence = scrub_pii_text(quote)[:300]

                role = str(row.get("role") or cand.role_hint or "").strip().lower() or None
                if role not in ("buyer", "winner", "employer", "issuer", None):
                    role = None

                cc = normalize_country_code(company.country)
                safe_cc = cc if cc in _SIGNAL_COUNTRIES else None

                verified.append(
                    VerifiedSignal(
                        company_key=company.company_key,
                        country=safe_cc,
                        signal_type=sig_type,
                        evidence=evidence,
                        quote=scrub_pii_text(quote)[:400],
                        evidence_url=item["url"],
                        source=cand.source,
                        source_kind=cand.source_kind,
                        published_text=cand.published_text or (parsed_date.isoformat() if parsed_date else None),
                        published_date=parsed_date,
                        expires_at=expires_at,
                        confidence=conf_val,
                        verifier_model=used_model,
                        role=role,
                    )
                )

        return verified, all_ok


def save_verified_signals(
    conn,
    company_key: str,
    signals: list[VerifiedSignal],
    *,
    record_check: bool = True,
) -> tuple[int, int]:
    """Insert verified signals idempotently; returns (inserted_total, inserted_high_intent)."""
    inserted = 0
    high_intent = 0
    for sig in signals:
        row = conn.execute(
            """INSERT INTO analytics.fact_signal
                   (company_key, signal_type, country, evidence, evidence_url, source,
                    published_text, published_date, quote, confidence, expires_at,
                    verifier_model, source_kind)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (company_key, signal_type, evidence_url) DO NOTHING
               RETURNING signal_id""",
            (
                sig.company_key,
                sig.signal_type,
                sig.country,
                sig.evidence,
                sig.evidence_url,
                sig.source,
                sig.published_text,
                sig.published_date,
                sig.quote,
                sig.confidence,
                sig.expires_at,
                sig.verifier_model,
                sig.source_kind,
            ),
        ).fetchone()
        if row is not None:
            inserted += 1
            if sig.signal_type in _HIGH_INTENT_TYPES:
                high_intent += 1

    if record_check:
        conn.execute(
            """INSERT INTO analytics.signal_checks (company_key, found, checked_at)
               VALUES (%s, %s, now())
               ON CONFLICT (company_key) DO UPDATE SET found = EXCLUDED.found, checked_at = now()""",
            (company_key, len(signals)),
        )
    return inserted, high_intent
