"""Signal providers for PostgreSQL `analytics.fact_signal` and `analytics.company_sources` (plus in-memory)."""

from __future__ import annotations

import logging
import os
import re
import threading
from typing import Protocol

from dotenv import load_dotenv

from agents.scorer.evidence import fold_text, is_valid_http_url, parse_date
from agents.scorer.schemas import EvidenceRecord, SignalType

load_dotenv()
logger = logging.getLogger("jusoor.scorer.signals")

_SIGNAL_TYPE_MAP: dict[str, SignalType] = {
    "expansion": "expansion",
    "growth": "expansion",
    "new_factory": "expansion",
    "new_line": "expansion",
    "new_product": "new_product",
    "product_launch": "new_product",
    "launch": "new_product",
    "hiring": "hiring",
    "job": "hiring",
    "jobs": "hiring",
    "recruitment": "hiring",
    "tender": "tender",
    "tenders": "tender",
    "rfq": "tender",
    "procurement": "tender",
    "trade_show": "trade_show",
    "exhibitor": "trade_show",
    "exhibition": "trade_show",
    "event": "trade_show",
    "regulation": "regulation",
    "regulatory": "regulation",
    "compliance": "regulation",
    "sfda": "regulation",
    "eda": "regulation",
    "funding": "funding",
    "investment": "funding",
    "ads": "ads",
    "advertising": "ads",
    "listed_company": "listed_company",
    "listed": "listed_company",
    "news": "news",
    "negative": "negative",
    "closed": "negative",
    "inactive": "negative",
}


_EXPANSION_KEYWORDS = (
    "new factory", "new line", "new lines", "production line", "new plant",
    "new branch", "new facility", "expansion", "expand", "expanding",
    "expanded", "expands", "مصنع جديد", "خط انتاج", "توسع", "التوسع", "توسعات",
)
_TENDER_KEYWORDS = ("tender", "tenders", "rfq", "rfp", "bid", "bids", "bidding", "مناقصه", "مناقصات", "طرح")
_HIRING_KEYWORDS = (
    "hiring", "vacancy", "vacancies", "recruiting", "recruitment", "now hiring",
    "توظيف", "التوظيف", "وظائف", "مطلوب",
)
_NEW_PRODUCT_KEYWORDS = (
    "launch", "launches", "launched", "launching", "new product", "new products",
    "new range", "اطلاق", "منتج جديد",
)
_TRADE_SHOW_KEYWORDS = (
    "exhibitor", "exhibitors", "exhibition", "exhibiting", "trade show", "trade fair",
    "gulfood", "expo", "معرض", "المعرض", "معارض",
)
_FUNDING_KEYWORDS = (
    "funding", "funding round", "raised", "series a", "series b", "seed round",
    "تمويل", "جوله تمويل",
)
_REGULATION_KEYWORDS = (
    "sfda", "regulation", "regulations", "labelling", "labeling", "تسجيل", "ترخيص",
)


def contains_whole_phrase(folded_text: str, phrase: str) -> bool:
    """True when `phrase` occurs as whole word(s) in `folded_text` (Unicode/Arabic-safe)."""
    if not folded_text or not phrase:
        return False
    return re.search(rf"(?<!\w){re.escape(phrase)}(?!\w)", folded_text) is not None


def map_signal_type(raw_type: str | None, text: str = "") -> SignalType:
    """Normalize PostgreSQL or search signal labels into Agent 5's `SignalType`."""
    norm = fold_text(raw_type).replace(" ", "_")
    if norm in _SIGNAL_TYPE_MAP:
        return _SIGNAL_TYPE_MAP[norm]
    norm_spaced = norm.replace("_", " ")
    for key, mapped in _SIGNAL_TYPE_MAP.items():
        if contains_whole_phrase(norm_spaced, key.replace("_", " ")):
            return mapped
    folded = fold_text(text)
    if any(contains_whole_phrase(folded, k) for k in _EXPANSION_KEYWORDS):
        return "expansion"
    if any(contains_whole_phrase(folded, k) for k in _TENDER_KEYWORDS):
        return "tender"
    if any(contains_whole_phrase(folded, k) for k in _HIRING_KEYWORDS):
        return "hiring"
    if any(contains_whole_phrase(folded, k) for k in _NEW_PRODUCT_KEYWORDS):
        return "new_product"
    if any(contains_whole_phrase(folded, k) for k in _TRADE_SHOW_KEYWORDS):
        return "trade_show"
    if any(contains_whole_phrase(folded, k) for k in _FUNDING_KEYWORDS):
        return "funding"
    if any(contains_whole_phrase(folded, k) for k in _REGULATION_KEYWORDS):
        return "regulation"
    return "news"


class SignalProvider(Protocol):
    """Abstract interface for fetching historical buying signals keyed by `company_key`."""

    def fetch_signals(self, company_keys: list[str]) -> dict[str, list[EvidenceRecord]]:
        ...


class InMemorySignalProvider:
    """In-memory provider used for unit tests, demos, and pre-loaded signal bundles."""

    def __init__(
        self,
        signals_by_key: dict[str, list[EvidenceRecord]] | None = None,
        sources_by_key: dict[str, list[str]] | None = None,
    ):
        self._data: dict[str, list[EvidenceRecord]] = {
            k: list(v) for k, v in (signals_by_key or {}).items()
        }
        self._sources: dict[str, list[str]] = {
            k: list(v) for k, v in (sources_by_key or {}).items()
        }

    def fetch_signals(self, company_keys: list[str]) -> dict[str, list[EvidenceRecord]]:
        return {k: list(self._data[k]) for k in company_keys if k in self._data}

    def fetch_company_sources(self, company_keys: list[str]) -> dict[str, list[str]]:
        return {k: list(self._sources[k]) for k in company_keys if k in self._sources}


class PostgresSignalProvider:
    """Read-only PostgreSQL reader for `analytics.fact_signal` and `analytics.company_sources`.

    Defaults to `JUSOOR_PG_DSN`. Lazy-imports `psycopg` and degrades gracefully (returning `{}`)
    if the driver, DSN, connection, or `analytics.fact_signal` table is not available yet.
    """

    def __init__(self, dsn: str | None = None):
        self.dsn = dsn if dsn is not None else os.getenv("JUSOOR_PG_DSN", "")
        self._conn = None
        self._lock = threading.Lock()
        self._has_fact_signal = False
        self._has_published_date = False
        self._has_company_sources = False

        if not self.dsn:
            logger.info("JUSOOR_PG_DSN not set; PostgresSignalProvider returning empty signals.")
            return
        try:
            import psycopg  # type: ignore[import-not-found]
        except ImportError:
            logger.info("psycopg package not installed; PostgresSignalProvider returning empty signals.")
            return
        try:
            self._conn = psycopg.connect(self.dsn, autocommit=True)
            self._conn.execute("SET default_transaction_read_only = on")
            self._conn.execute("SET statement_timeout = '30s'")
            sig_reg = self._conn.execute("SELECT to_regclass('analytics.fact_signal')").fetchone()
            src_reg = self._conn.execute("SELECT to_regclass('analytics.company_sources')").fetchone()
            self._has_fact_signal = bool(sig_reg and sig_reg[0])
            self._has_company_sources = bool(src_reg and src_reg[0])
            if self._has_fact_signal:
                col_row = self._conn.execute(
                    """
                    SELECT 1
                    FROM information_schema.columns
                    WHERE table_schema = 'analytics'
                      AND table_name = 'fact_signal'
                      AND column_name = 'published_date'
                    """
                ).fetchone()
                self._has_published_date = bool(col_row)
            else:
                logger.info(
                    "analytics.fact_signal table not found in Postgres; run python -m shared.db.setup"
                )
        except Exception as exc:
            logger.warning("PostgresSignalProvider unavailable (%s); returning empty signals.", type(exc).__name__)
            self._has_fact_signal = False
            self._has_published_date = False
            self._has_company_sources = False

    def __enter__(self) -> PostgresSignalProvider:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    @property
    def is_ready(self) -> bool:
        return self._conn is not None and self._has_fact_signal

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None
                self._has_fact_signal = False
                self._has_published_date = False
                self._has_company_sources = False

    def fetch_signals(self, company_keys: list[str]) -> dict[str, list[EvidenceRecord]]:
        """Read verified buying signals for `company_keys` from `analytics.fact_signal`."""
        if not self._has_fact_signal or self._conn is None or not company_keys:
            return {}
        date_col = "published_date" if self._has_published_date else "NULL AS published_date"
        try:
            with self._lock:
                if self._conn is None:
                    return {}
                rows = self._conn.execute(
                    f"""
                    SELECT company_key, signal_type, evidence, evidence_url, source,
                           {date_col}, published_text, collected_at
                    FROM analytics.fact_signal
                    WHERE company_key = ANY(%s)
                      AND evidence_url IS NOT NULL
                    ORDER BY published_date DESC NULLS LAST
                    """,
                    (list(company_keys),),
                ).fetchall()
        except Exception as exc:
            logger.warning("Failed to read analytics.fact_signal from Postgres (%s).", type(exc).__name__)
            return {}

        grouped: dict[str, list[EvidenceRecord]] = {}
        for idx, row in enumerate(rows, start=1):
            key, sig_type, evidence_text, url, source, published_date, published_text, collected_at = row
            if not key or not is_valid_http_url(url):
                continue
            parsed_date = parse_date(published_date) or parse_date(published_text)
            mapped_type = map_signal_type(sig_type, str(evidence_text or ""))
            grouped.setdefault(str(key), []).append(
                EvidenceRecord(
                    evidence_id=f"ev_pg_{idx}",
                    signal_type=mapped_type,
                    claim=str(evidence_text or sig_type)[:300],
                    source_url=str(url).strip(),
                    snippet=str(evidence_text or "")[:300],
                    observed_date=parsed_date.isoformat() if parsed_date else None,
                    source_name=str(source or "postgres_fact_signal"),
                    trust_weight=0.85,
                )
            )
        return grouped

    def fetch_company_sources(self, company_keys: list[str]) -> dict[str, list[str]]:
        """Read source URLs for `company_keys` from `analytics.company_sources` (already in collector_pg.sql)."""
        if not self._has_company_sources or self._conn is None or not company_keys:
            return {}
        try:
            with self._lock:
                if self._conn is None:
                    return {}
                rows = self._conn.execute(
                    """
                    SELECT DISTINCT company_key, source_url
                    FROM analytics.company_sources
                    WHERE company_key = ANY(%s)
                      AND coalesce(source_url, '') <> ''
                    """,
                    (list(company_keys),),
                ).fetchall()
        except Exception as exc:
            logger.warning("Failed to read analytics.company_sources from Postgres (%s).", type(exc).__name__)
            return {}

        sources: dict[str, list[str]] = {}
        for key, url in rows:
            if not key or not is_valid_http_url(url):
                continue
            bucket = sources.setdefault(str(key), [])
            clean_url = str(url).strip()
            if clean_url not in bucket and len(bucket) < 10:
                bucket.append(clean_url)
        return sources
