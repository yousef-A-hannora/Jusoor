import logging
import math

import psycopg

from shared.db.duckdb_repository import (
    COUNTRY_NAME_TO_CODE,
    _GENERIC_SQL_KEYWORDS,
    _MANUFACTURER_NOISE_TERMS,
    _escape_like_term,
    normalize_country_codes,
)
from shared.embeddings.sovereign_embedder import (
    SovereignEmbedder,
    build_company_document,
    content_hash,
)
from shared.schemas.lead_schemas import LeadRecord, LeadTier

logger = logging.getLogger("jusoor.postgres")

_ENRICHABLE_FIELDS = ("phone", "email", "website", "industry", "description", "address")


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def _format_pgvector(vec: list[float]) -> str:
    return "[" + ",".join(f"{v:.7f}" for v in vec) + "]"


class PostgresGoldRepository:
    """PostgreSQL + pgvector RAG repository reading exclusively from `gold.companies`."""

    def __init__(self, dsn: str, read_only: bool = True):
        self.db_path = "postgres (gold.companies)"
        self.dsn = dsn
        self._conn = psycopg.connect(dsn, autocommit=True)
        if read_only:
            self._conn.execute("SET default_transaction_read_only = on")
        self._conn.execute("SET statement_timeout = '120s'")
        self._has_pgvector = self._detect_pgvector()

    def close(self) -> None:
        self._conn.close()

    def _detect_pgvector(self) -> bool:
        try:
            row = self._conn.execute(
                "SELECT 1 FROM pg_extension WHERE extname = 'vector'"
            ).fetchone()
            return row is not None
        except Exception:
            return False

    def _embeddings_table_exists(self) -> bool:
        try:
            row = self._conn.execute(
                "SELECT to_regclass('gold.company_embeddings')"
            ).fetchone()
            return bool(row and row[0])
        except Exception:
            return False

    def count_by_tier(self) -> dict[str, int]:
        gold_count = self._conn.execute("SELECT COUNT(*) FROM gold.companies").fetchone()[0]
        embedded_count = 0
        if self._embeddings_table_exists():
            embedded_count = self._conn.execute(
                "SELECT COUNT(*) FROM gold.company_embeddings"
            ).fetchone()[0]
        return {"golden": int(gold_count), "embeddings_indexed": int(embedded_count)}

    def search_gold_rag(
        self,
        query_embedding: list[float] | None = None,
        keywords: set[str] | None = None,
        countries: set[str] | None = None,
        home_country: str = "",
        exclude_company_name: str = "",
        limit: int = 120,
        priority_keywords: list[str] | None = None,
        business_model: str = "",
    ) -> list[tuple[LeadRecord, float]]:
        """Retrieve `gold.companies` candidates via pgvector RAG + keyword/country fallback.

        Returns a list of `(LeadRecord, semantic_similarity)` tuples (all `tier='golden'`).
        """
        has_vectors = bool(query_embedding and self._embeddings_table_exists())
        results_by_key: dict[str, tuple[LeadRecord, float]] = {}

        if has_vectors and query_embedding is not None:
            vec_rows = self._vector_search_gold(
                query_embedding=query_embedding,
                exclude_company_name=exclude_company_name,
                business_model=business_model,
                keywords=keywords or set(),
                priority_keywords=priority_keywords,
                limit=limit,
            )
            for rec, sim in vec_rows:
                results_by_key[rec.id] = (rec, sim)

        # Hybrid complement: also pull top SQL keyword hits in gold.companies so exact EN/AR terms are covered.
        kw_records = self.search_candidates(
            tier="golden",
            keywords=keywords or set(),
            countries=countries or set(),
            home_country=home_country,
            exclude_company_name=exclude_company_name,
            limit=limit,
            priority_keywords=priority_keywords,
            business_model=business_model,
        )
        for rec in kw_records:
            if rec.id not in results_by_key:
                results_by_key[rec.id] = (rec, 0.0)

        return list(results_by_key.values())[:limit]

    def _vector_search_gold(
        self,
        query_embedding: list[float],
        exclude_company_name: str,
        business_model: str,
        keywords: set[str],
        priority_keywords: list[str] | None,
        limit: int,
    ) -> list[tuple[LeadRecord, float]]:
        where_clauses: list[str] = []
        params: list[object] = []

        if exclude_company_name:
            where_clauses.append("lower(trim(c.company_name)) != %s")
            params.append(exclude_company_name.strip().lower())

        kw_list = self._build_kw_list(keywords, priority_keywords)
        if business_model == "manufacturer":
            for term in _MANUFACTURER_NOISE_TERMS:
                if any(term in kw or kw in term for kw in kw_list):
                    continue
                like = f"%{term}%"
                where_clauses.append(
                    "(lower(coalesce(c.industry, '')) NOT LIKE %s "
                    "AND lower(coalesce(c.description, '')) NOT LIKE %s)"
                )
                params.extend([like, like])

        where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

        if self._has_pgvector:
            vec_literal = _format_pgvector(query_embedding)
            sql = f"""
                SELECT
                    c.company_id, c.company_key, c.company_name, c.country, c.city,
                    c.industry, c.description, c.email, c.phone, c.website, c.domain,
                    c.head_count, c.address, c.signal_count,
                    (1.0 - (e.embedding <=> %s::vector)) AS sim
                FROM gold.companies c
                JOIN gold.company_embeddings e ON e.company_key = c.company_key
                {where_sql}
                ORDER BY e.embedding <=> %s::vector ASC
                LIMIT %s
            """
            rows = self._conn.execute(sql, [vec_literal, *params, vec_literal, limit]).fetchall()
            return self._rows_to_scored_records(rows)

        # Fallback if pgvector extension is not installed: fetch float8[] embeddings & compute cosine in Python.
        sql = f"""
            SELECT
                c.company_id, c.company_key, c.company_name, c.country, c.city,
                c.industry, c.description, c.email, c.phone, c.website, c.domain,
                c.head_count, c.address, c.signal_count, e.embedding_arr
            FROM gold.companies c
            JOIN gold.company_embeddings e ON e.company_key = c.company_key
            {where_sql}
        """
        raw_rows = self._conn.execute(sql, params).fetchall()
        scored_rows = []
        for row in raw_rows:
            emb = row[14] or []
            sim = _cosine_similarity(query_embedding, list(emb))
            scored_rows.append((*row[:14], sim))
        scored_rows.sort(key=lambda r: r[14], reverse=True)
        return self._rows_to_scored_records(scored_rows[:limit])

    def search_candidates(
        self,
        tier: LeadTier = "golden",
        keywords: set[str] | None = None,
        countries: set[str] | None = None,
        home_country: str = "",
        exclude_company_name: str = "",
        limit: int = 120,
        priority_keywords: list[str] | None = None,
        business_model: str = "",
    ) -> list[LeadRecord]:
        if tier != "golden":
            return []

        country_codes = normalize_country_codes(countries or set())
        home_code = COUNTRY_NAME_TO_CODE.get(home_country.strip().lower(), "")
        kw_list = self._build_kw_list(keywords or set(), priority_keywords)

        where_clauses: list[str] = []
        where_params: list[object] = []

        if exclude_company_name:
            where_clauses.append("lower(trim(company_name)) != %s")
            where_params.append(exclude_company_name.strip().lower())

        kw_hit_expr = "0"
        kw_hit_params: list[str] = []
        if kw_list:
            kw_parts: list[str] = []
            hit_parts: list[str] = []
            for kw in kw_list:
                like = f"%{kw}%"
                cond = (
                    "(lower(coalesce(industry, '')) LIKE %s "
                    "OR lower(company_name) LIKE %s "
                    "OR lower(coalesce(description, '')) LIKE %s)"
                )
                kw_parts.append(cond)
                where_params.extend([like, like, like])
                hit_parts.append(f"(CASE WHEN {cond} THEN 1 ELSE 0 END)")
                kw_hit_params.extend([like, like, like])
            where_clauses.append("(" + " OR ".join(kw_parts) + ")")
            kw_hit_expr = " + ".join(hit_parts)

        if business_model == "manufacturer":
            for term in _MANUFACTURER_NOISE_TERMS:
                if any(term in kw or kw in term for kw in kw_list):
                    continue
                like = f"%{term}%"
                where_clauses.append(
                    "(lower(coalesce(industry, '')) NOT LIKE %s "
                    "AND lower(coalesce(description, '')) NOT LIKE %s)"
                )
                where_params.extend([like, like])

        where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

        order_params: list[str] = []
        geo_cases: list[str] = []
        if home_code:
            geo_cases.append("WHEN country = %s THEN 2")
            order_params.append(home_code)
        if country_codes:
            placeholders = ", ".join("%s" for _ in country_codes)
            geo_cases.append(f"WHEN country IN ({placeholders}) THEN 1")
            order_params.extend(country_codes)
        geo_order = f"(CASE {' '.join(geo_cases)} ELSE 0 END) DESC," if geo_cases else ""

        inner_sql = f"""
            SELECT
                company_id, company_key, company_name, country, city,
                industry, description, email, phone, website, domain,
                head_count, address, signal_count,
                ({kw_hit_expr}) AS kw_hits
            FROM gold.companies
            {where_sql}
        """
        sql = f"""
            SELECT * FROM ({inner_sql}) AS candidates
            ORDER BY (CASE WHEN kw_hits >= 2 THEN 2 WHEN kw_hits = 1 THEN 1 ELSE 0 END) DESC,
                     {geo_order}
                     kw_hits DESC,
                     signal_count DESC,
                     (CASE WHEN email IS NOT NULL THEN 1 ELSE 0 END) DESC,
                     (CASE WHEN phone IS NOT NULL THEN 1 ELSE 0 END) DESC
            LIMIT %s
        """
        rows = self._conn.execute(sql, [*kw_hit_params, *where_params, *order_params, limit]).fetchall()
        return [rec for rec, _sim in self._rows_to_scored_records(rows)]

    def _rows_to_scored_records(self, rows: list[tuple]) -> list[tuple[LeadRecord, float]]:
        all_keys = [r[1] for r in rows if r[1]]
        sources_map = self._fetch_source_urls(all_keys)
        signals_map = self._fetch_signals([r[1] for r in rows if r[13] and r[13] > 0])

        out: list[tuple[LeadRecord, float]] = []
        for row in rows:
            (
                company_id,
                company_key,
                company_name,
                country,
                city,
                industry,
                description,
                email,
                phone,
                website,
                domain,
                head_count,
                address,
                _signal_count,
                score_val,
            ) = row

            raw_fields = {
                "phone": phone,
                "email": email,
                "website": website,
                "industry": industry,
                "description": description,
                "address": address,
            }
            missing = [f for f in _ENRICHABLE_FIELDS if not raw_fields.get(f)]
            rec = LeadRecord(
                id=str(company_key or company_id),
                tier="golden",
                company_name=company_name,
                category=industry or "Uncategorized",
                subcategories=[],
                country=country,
                location=city or address or country,
                description=description,
                email=email,
                phone=phone,
                website=website,
                domain=domain,
                address=address,
                company_size=head_count,
                buying_signals=signals_map.get(company_key, []),
                source_urls=sources_map.get(company_key, []),
                missing_fields=missing,
            )
            sim = max(0.0, min(1.0, float(score_val or 0.0))) if len(row) == 15 else 0.0
            out.append((rec, sim))
        return out

    def _fetch_signals(self, company_keys: list[str]) -> dict[str, list[str]]:
        if not company_keys:
            return {}
        try:
            exists = self._conn.execute("SELECT to_regclass('analytics.fact_signal')").fetchone()
            if not exists or not exists[0]:
                return {}
            placeholders = ", ".join("%s" for _ in company_keys)
            rows = self._conn.execute(
                f"""
                SELECT company_key, signal_type, evidence
                FROM analytics.fact_signal
                WHERE company_key IN ({placeholders})
                """,
                company_keys,
            ).fetchall()
            signals: dict[str, list[str]] = {}
            for key, sig_type, evidence in rows:
                label = f"{sig_type}: {evidence}" if evidence else str(sig_type)
                signals.setdefault(key, []).append(label[:160])
            return signals
        except Exception:
            return {}

    def _fetch_source_urls(self, company_keys: list[str]) -> dict[str, list[str]]:
        if not company_keys:
            return {}
        try:
            exists = self._conn.execute("SELECT to_regclass('analytics.company_sources')").fetchone()
            if not exists or not exists[0]:
                return {}
            placeholders = ", ".join("%s" for _ in company_keys)
            rows = self._conn.execute(
                f"""
                SELECT DISTINCT company_key, source_url
                FROM analytics.company_sources
                WHERE company_key IN ({placeholders})
                  AND source_url IS NOT NULL
                  AND source_url != ''
                """,
                company_keys,
            ).fetchall()
            sources: dict[str, list[str]] = {}
            for key, url in rows:
                urls = sources.setdefault(key, [])
                if len(urls) < 5:
                    urls.append(str(url))
            return sources
        except Exception:
            return {}

    @staticmethod
    def _build_kw_list(keywords: set[str], priority_keywords: list[str] | None) -> list[str]:
        kw_list: list[str] = []
        seen: set[str] = set()
        for raw_kw in [*(priority_keywords or []), *sorted(keywords)]:
            kw = _escape_like_term(raw_kw)
            if len(kw) < 3 or kw in _GENERIC_SQL_KEYWORDS or kw in seen:
                continue
            kw_list.append(kw)
            seen.add(kw)
            if len(kw_list) >= 30:
                break
        return kw_list


class PostgresGoldIndexer:
    """Indexes `gold.companies` into `gold.company_embeddings` using SovereignEG/embeddinggemma-300m."""

    def __init__(self, dsn: str, embedder: SovereignEmbedder, dims: int = 768):
        self.dsn = dsn
        self.embedder = embedder
        self.dims = dims
        self._conn = psycopg.connect(dsn, autocommit=True)
        self._has_pgvector = self._ensure_schema()

    def close(self) -> None:
        self._conn.close()

    def _ensure_schema(self) -> bool:
        has_vector = False
        try:
            self._conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
            has_vector = True
        except Exception as exc:
            logger.warning("pgvector extension unavailable (%s); using DOUBLE PRECISION[] fallback.", exc)

        if has_vector:
            self._conn.execute(
                f"""
                CREATE TABLE IF NOT EXISTS gold.company_embeddings (
                    company_key  TEXT PRIMARY KEY,
                    content_hash TEXT NOT NULL,
                    embedding    vector({self.dims}) NOT NULL,
                    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            self._conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_gold_company_embeddings_hnsw
                ON gold.company_embeddings USING hnsw (embedding vector_cosine_ops)
                """
            )
        else:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS gold.company_embeddings (
                    company_key   TEXT PRIMARY KEY,
                    content_hash  TEXT NOT NULL,
                    embedding_arr DOUBLE PRECISION[] NOT NULL,
                    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
        return has_vector

    def index_missing_or_changed(self, batch_size: int = 32) -> dict[str, int]:
        rows = self._conn.execute(
            """
            SELECT c.company_key, c.company_name, c.industry, c.country, c.city, c.description
            FROM gold.companies c
            """
        ).fetchall()

        existing_hashes = dict(
            self._conn.execute(
                "SELECT company_key, content_hash FROM gold.company_embeddings"
            ).fetchall()
        )

        to_embed: list[tuple[str, str, str]] = []
        for company_key, name, industry, country, city, desc in rows:
            doc = build_company_document(
                company_name=name,
                industry=industry,
                country=country,
                city=city,
                description=desc,
            )
            h = content_hash(doc)
            if existing_hashes.get(company_key) != h:
                to_embed.append((company_key, h, doc))

        if not to_embed:
            return {"total_gold": len(rows), "newly_embedded": 0}

        for i in range(0, len(to_embed), batch_size):
            chunk = to_embed[i : i + batch_size]
            vectors = self.embedder.embed_texts([item[2] for item in chunk], batch_size=batch_size)
            for (company_key, h, _doc), vec in zip(chunk, vectors):
                if self._has_pgvector:
                    self._conn.execute(
                        """
                        INSERT INTO gold.company_embeddings (company_key, content_hash, embedding, updated_at)
                        VALUES (%s, %s, %s::vector, NOW())
                        ON CONFLICT (company_key) DO UPDATE SET
                            content_hash = EXCLUDED.content_hash,
                            embedding = EXCLUDED.embedding,
                            updated_at = NOW()
                        """,
                        (company_key, h, _format_pgvector(vec)),
                    )
                else:
                    self._conn.execute(
                        """
                        INSERT INTO gold.company_embeddings (company_key, content_hash, embedding_arr, updated_at)
                        VALUES (%s, %s, %s, NOW())
                        ON CONFLICT (company_key) DO UPDATE SET
                            content_hash = EXCLUDED.content_hash,
                            embedding_arr = EXCLUDED.embedding_arr,
                            updated_at = NOW()
                        """,
                        (company_key, h, vec),
                    )

        return {"total_gold": len(rows), "newly_embedded": len(to_embed)}
